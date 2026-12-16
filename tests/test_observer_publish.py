"""The publisher: pushes the observer feed to an operator-run relay over HTTPS (#25).

TRD §41.1 (D-122). A fake relay behind ``httpx.MockTransport`` implements the ingest contract
(``amaw-observer-ingest-v1``) in memory, so nothing touches the network. The tests check that
batches arrive in order and complete, that a restart resumes from the relay's cursor, that a
lost response is retried without duplicates, that a dead relay never fails a run, and that a
missing configuration is refused before a run starts.
"""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

import amaw_cli
from agents.scripted import build_scripted_players, deterministic_umpire, run_deterministic_game
from app import database, game_service, scenarios
from observer import feed as observer
from observer import publish
from tests.api_helpers import FIXTURE_DIR
from tests.cli_helpers import capture_run_cli, invoke_run

TOKEN = "relay-token-for-tests-0123456789"


class FakeRelay:
    """The relay's ingest contract, in memory."""

    def __init__(self) -> None:
        self.items: dict[str, dict[int, dict]] = {}
        self.snapshots: dict[str, dict] = {}
        self.posts: list[dict] = []
        self.fail_next_after_storing = 0
        self.reject_with: int | None = None
        self.stories: dict[str, dict] = {}
        self.cards: dict[str, dict[int, bytes]] = {}
        self.public: dict[str, bool] = {}

    def put(self, game_id: str, rest: list[str], request: httpx.Request) -> httpx.Response:
        """The story, card and visibility calls (D-132): only for a game already published."""
        if game_id not in self.snapshots:
            return httpx.Response(404, json={"detail": "no such game"})
        if rest == ["story"]:
            body = json.loads(request.content)
            assert body["contract"] == "amaw-observer-story-v1"
            self.stories[game_id] = body
        elif rest[0] == "cards":
            assert request.headers["content-type"] == "image/png"
            self.cards.setdefault(game_id, {})[int(rest[1])] = request.content
        elif rest == ["visibility"]:
            self.public[game_id] = json.loads(request.content)["public"]
        else:
            return httpx.Response(404, json={"detail": "unknown call"})
        return httpx.Response(200, json={"stored": True})

    def cursor(self, game_id: str) -> int:
        return max(self.items.get(game_id, {}), default=0)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"detail": "ingest token required"})
        if self.reject_with is not None:
            return httpx.Response(self.reject_with, json={"detail": "rejected"})
        parts = request.url.path.strip("/").split("/")
        game_id = parts[2]
        if request.method == "PUT":
            return self.put(game_id, parts[3:], request)
        if request.method == "GET" and parts[-1] == "cursor":
            return httpx.Response(200, json={"cursor": self.cursor(game_id)})
        body = json.loads(request.content)
        assert body["contract"] == "amaw-observer-ingest-v1"
        assert body["snapshot"]["game"]["id"] == game_id
        seqs = [item["seq"] for item in body["items"]]
        assert seqs == sorted(set(seqs))
        self.posts.append(body)
        self.snapshots[game_id] = body["snapshot"]
        for item in body["items"]:
            self.items.setdefault(game_id, {}).setdefault(item["seq"], item)
        if self.fail_next_after_storing:
            self.fail_next_after_storing -= 1
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, json={"cursor": self.cursor(game_id)})

    def client(self) -> httpx.Client:
        return httpx.Client(base_url="https://relay.test", transport=httpx.MockTransport(self.handler))


def _play(path: Path, *, finish: bool = True) -> uuid.UUID:
    engine = database.engine_for_path(path)
    database.initialize_database(engine)
    try:
        scenario = scenarios.load_scenario(FIXTURE_DIR)
        creation = scenarios.create_game_from_scenario(engine, scenario)
        game_service.start_game(engine, creation.game_id)
        if finish:
            players = build_scripted_players(scenario.game.turn_order)
            run_deterministic_game(engine, creation.game_id, players, deterministic_umpire())
    finally:
        engine.dispose()
    return creation.game_id


@pytest.fixture(scope="module")
def finished(tmp_path_factory) -> tuple[Path, uuid.UUID]:
    path = tmp_path_factory.mktemp("publish") / "game.db"
    return path, _play(path)


@pytest.fixture
def reader(finished):
    engine = observer.read_only_engine(finished[0])
    yield engine
    engine.dispose()


def _publisher(reader, game_id, relay: FakeRelay, **kwargs) -> publish.Publisher:
    return publish.Publisher(
        reader, game_id, client=relay.client(), token=TOKEN,
        batch_size=kwargs.pop("batch_size", 50), poll_seconds=0.01, retry_seconds=0.01, **kwargs,
    )


def test_backfill_sends_the_whole_feed_in_order(finished, reader) -> None:
    _, game_id = finished
    relay = FakeRelay()

    sent = _publisher(reader, game_id, relay).run(follow=False)

    expected = observer.feed(reader, game_id)["items"]
    stored = [relay.items[str(game_id)][seq] for seq in sorted(relay.items[str(game_id)])]
    assert sent == len(expected)
    # The relay receives exactly the feed's items: nothing added, nothing filtered.
    assert stored == json.loads(json.dumps(expected))
    assert len(relay.posts) > 1 and all(len(p["items"]) <= 50 for p in relay.posts)
    assert relay.snapshots[str(game_id)]["game"]["status"] == "complete"


def test_a_restart_resumes_from_the_relays_cursor(finished, reader) -> None:
    _, game_id = finished
    relay = FakeRelay()
    _publisher(reader, game_id, relay, batch_size=40).push_once()
    resumed_from = relay.cursor(str(game_id))
    relay.posts.clear()

    _publisher(reader, game_id, relay).run(follow=False)

    assert relay.posts[0]["items"][0]["seq"] > resumed_from
    assert sorted(relay.items[str(game_id)]) == [
        item["seq"] for item in observer.feed(reader, game_id)["items"]
    ]


def test_a_lost_response_is_retried_without_duplicates(finished, reader) -> None:
    _, game_id = finished
    relay = FakeRelay()
    relay.fail_next_after_storing = 2

    _publisher(reader, game_id, relay).run(follow=False)

    seqs = [item["seq"] for item in observer.feed(reader, game_id)["items"]]
    assert sorted(relay.items[str(game_id)]) == seqs


@pytest.mark.parametrize("status", [401, 413, 422])
def test_a_refusal_stops_the_publisher_with_a_clear_error(finished, reader, status) -> None:
    _, game_id = finished
    relay = FakeRelay()
    relay.reject_with = status
    with pytest.raises(publish.PublishError, match=str(status)):
        _publisher(reader, game_id, relay).run(follow=False)


def test_following_a_live_game_ends_when_it_completes(tmp_path) -> None:
    path = tmp_path / "live.db"
    game_id = _play(path, finish=False)
    relay = FakeRelay()
    engine = observer.read_only_engine(path)
    done = threading.Event()
    try:
        publisher = _publisher(engine, game_id, relay)
        thread = threading.Thread(target=lambda: (publisher.run(follow=True), done.set()))
        thread.start()

        writer = database.engine_for_path(path)
        scenario = scenarios.load_scenario(FIXTURE_DIR)
        run_deterministic_game(
            writer, game_id, build_scripted_players(scenario.game.turn_order),
            deterministic_umpire(),
        )
        writer.dispose()
        thread.join(timeout=30)
        final = observer.feed(engine, game_id)["items"]
    finally:
        engine.dispose()

    assert done.is_set(), "the publisher should stop once the game is complete and sent"
    assert sorted(relay.items[str(game_id)]) == [item["seq"] for item in final]
    assert relay.snapshots[str(game_id)]["game"]["status"] == "complete"


def test_a_dead_relay_never_raises_from_the_background(finished) -> None:
    path, game_id = finished
    engine = observer.read_only_engine(path)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = httpx.Client(base_url="https://relay.test", transport=httpx.MockTransport(refuse))
    try:
        thread, stop = publish.publish_in_background(
            engine, lambda: game_id, client=client, token=TOKEN,
            poll_seconds=0.01, retry_seconds=0.01, drain_seconds=0.2,
        )
        stop.set()
        thread.join(timeout=5)
    finally:
        engine.dispose()
    assert not thread.is_alive()


def test_the_background_publisher_drains_before_it_stops(finished) -> None:
    """Setting stop still sends what the feed holds, so the end of a run reaches the relay."""
    path, game_id = finished
    engine = observer.read_only_engine(path)
    relay = FakeRelay()
    try:
        thread, stop = publish.publish_in_background(
            engine, lambda: game_id, client=relay.client(), token=TOKEN,
            poll_seconds=0.01, retry_seconds=0.01, drain_seconds=10,
        )
        stop.set()
        thread.join(timeout=15)
        expected = [item["seq"] for item in observer.feed(engine, game_id)["items"]]
    finally:
        engine.dispose()
    assert sorted(relay.items[str(game_id)]) == expected


# --- configuration and CLI -----------------------------------------------------------------


@pytest.fixture
def no_relay_env(monkeypatch, tmp_path):
    monkeypatch.delenv("AMAW_RELAY_URL", raising=False)
    monkeypatch.delenv("AMAW_RELAY_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)  # no .env to fall back on


def test_relay_settings_need_url_and_token(no_relay_env, monkeypatch) -> None:
    with pytest.raises(publish.PublishError, match="AMAW_RELAY_URL"):
        publish.relay_settings()
    monkeypatch.setenv("AMAW_RELAY_URL", "http://relay.example.com")
    monkeypatch.setenv("AMAW_RELAY_TOKEN", TOKEN)
    with pytest.raises(publish.PublishError, match="https"):
        publish.relay_settings()
    monkeypatch.setenv("AMAW_RELAY_URL", "https://relay.example.com/")
    settings = publish.relay_settings()
    assert settings.url == "https://relay.example.com" and settings.token == TOKEN


def test_relay_settings_allow_plain_http_only_to_this_machine(no_relay_env, monkeypatch) -> None:
    monkeypatch.setenv("AMAW_RELAY_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AMAW_RELAY_TOKEN", TOKEN)
    assert publish.relay_settings().url == "http://127.0.0.1:8000"


def test_cli_publish_refuses_without_configuration(no_relay_env, finished, monkeypatch) -> None:
    monkeypatch.setenv("AMAW_DATABASE_PATH", str(finished[0]))
    result = CliRunner().invoke(amaw_cli.app, ["publish", str(finished[1])])
    assert result.exit_code == 2 and "AMAW_RELAY_URL" in result.output


def test_cli_publish_backfills_a_finished_game(finished, monkeypatch) -> None:
    path, game_id = finished
    relay = FakeRelay()
    monkeypatch.setenv("AMAW_DATABASE_PATH", str(path))
    monkeypatch.setenv("AMAW_RELAY_URL", "https://relay.test")
    monkeypatch.setenv("AMAW_RELAY_TOKEN", TOKEN)
    monkeypatch.setattr(publish, "_client", lambda settings: relay.client())

    result = CliRunner().invoke(amaw_cli.app, ["publish", str(game_id)])

    assert result.exit_code == 0, result.output
    assert f"cursor {relay.cursor(str(game_id))}" in result.output
    assert relay.snapshots[str(game_id)]["game"]["status"] == "complete"


def test_run_publish_refuses_before_the_run_without_configuration(
    tmp_path, monkeypatch, no_relay_env
) -> None:
    captured = capture_run_cli(tmp_path, monkeypatch)
    result = invoke_run(FIXTURE_DIR, "--publish")
    assert result.exit_code == 2 and "AMAW_RELAY_URL" in result.output
    assert "runner_options" not in captured


def test_run_publish_with_an_unreachable_relay_leaves_the_run_unchanged(
    tmp_path, monkeypatch, no_relay_env
) -> None:
    captured = capture_run_cli(tmp_path, monkeypatch)
    # A closed local port: connection refused at once, no network involved.
    monkeypatch.setenv("AMAW_RELAY_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AMAW_RELAY_TOKEN", TOKEN)

    plain = invoke_run(FIXTURE_DIR)
    published = invoke_run(FIXTURE_DIR, "--publish")

    assert plain.exit_code == published.exit_code == 0, published.output
    assert plain.stdout == published.stdout
    assert "runner_options" in captured
    assert not [t for t in threading.enumerate() if t.name == "amaw-publish"]


# --- the story, cards and public flag (D-132, TRD §41.1) -----------------------------------


@pytest.fixture
def relay_env(finished, monkeypatch, tmp_path):
    """The CLI pointed at a fake relay, with exports written under a scratch directory."""
    path, _ = finished
    relay = FakeRelay()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AMAW_DATABASE_PATH", str(path))
    monkeypatch.setenv("AMAW_RELAY_URL", "https://relay.test")
    monkeypatch.setenv("AMAW_RELAY_TOKEN", TOKEN)
    monkeypatch.setattr(publish, "_client", lambda settings: relay.client())
    return relay


def test_story_body_carries_the_story_the_facts_and_the_model_credit(canonical_export) -> None:
    """The frontend gets what card 1 and card 5 show, as data (#18, D-132)."""
    from aar.facts import run_facts
    from aar.model import build_report
    from aar.story import fallback_story

    story = fallback_story(build_report(canonical_export), canonical_export)
    body = publish.story_body(story, run_facts(canonical_export))

    assert body["contract"] == "amaw-observer-story-v1"
    assert body["story"]["schema_version"] == "story-v1"
    assert body["story"]["result"]["headline"] == story.result.headline
    assert body["story"]["narrated"] is False
    assert body["facts"]["turns"] == run_facts(canonical_export).turns
    assert isinstance(body["credit"], str)
    json.dumps(body)  # plain JSON, nothing left for the relay to interpret


def test_cli_publish_sends_the_story_of_a_finished_game(relay_env, finished) -> None:
    _, game_id = finished
    result = CliRunner().invoke(amaw_cli.app, ["publish", str(game_id)])

    assert result.exit_code == 0, result.output
    story = relay_env.stories[str(game_id)]
    assert story["story"]["result"]["headline"]
    assert story["story"]["narrated"] is False
    assert "story" in result.output
    # Visibility is left alone unless asked: a game stays private by default.
    assert str(game_id) not in relay_env.public


def test_cli_publish_reuses_a_saved_narration(relay_env, finished, canonical_export) -> None:
    """A narrated story beside the export is what the frontend shows (D-132)."""
    from aar.model import build_report
    from aar.story import fallback_story
    from app.config import Settings
    from amaw_cli.exports import _build_export, _default_export_path

    _, game_id = finished
    record = _build_export(str(game_id))
    story = fallback_story(build_report(record), record).model_copy(update={"narrated": True})
    calls: list[str] = []

    def saved(path: Path, rec: dict):
        calls.append(str(path))
        from aar.narrator import Narration
        return Narration(story=story, errors=[], usage=[], cached=True)

    import aar.narrator
    original = aar.narrator.load_narration
    aar.narrator.load_narration = saved
    try:
        result = CliRunner().invoke(amaw_cli.app, ["publish", str(game_id)])
    finally:
        aar.narrator.load_narration = original

    assert result.exit_code == 0, result.output
    expected = _default_export_path(Settings(), str(game_id)).parent / f"{game_id}-aar"
    assert calls == [str(expected / "narration.json")]
    assert relay_env.stories[str(game_id)]["story"]["narrated"] is True


def test_cli_publish_no_story_sends_the_feed_only(relay_env, finished) -> None:
    _, game_id = finished
    result = CliRunner().invoke(amaw_cli.app, ["publish", str(game_id), "--no-story"])
    assert result.exit_code == 0, result.output
    assert relay_env.stories == {} and relay_env.snapshots


def test_cli_publish_sends_no_story_for_an_unfinished_game(tmp_path, monkeypatch) -> None:
    path = tmp_path / "live.db"
    game_id = _play(path, finish=False)
    relay = FakeRelay()
    monkeypatch.setenv("AMAW_DATABASE_PATH", str(path))
    monkeypatch.setenv("AMAW_RELAY_URL", "https://relay.test")
    monkeypatch.setenv("AMAW_RELAY_TOKEN", TOKEN)
    monkeypatch.setattr(publish, "_client", lambda settings: relay.client())

    result = CliRunner().invoke(amaw_cli.app, ["publish", str(game_id), "--no-follow"])

    assert result.exit_code == 0, result.output
    assert relay.stories == {}


@pytest.mark.parametrize(("flag", "expected"), [("--public", True), ("--private", False)])
def test_cli_publish_sets_the_games_visibility(relay_env, finished, flag, expected) -> None:
    _, game_id = finished
    result = CliRunner().invoke(amaw_cli.app, ["publish", str(game_id), flag])
    assert result.exit_code == 0, result.output
    assert relay_env.public[str(game_id)] is expected
    if expected:
        assert "anyone" in result.output  # the operator is told what public means


def test_report_publish_sends_the_rendered_story_and_the_card_pngs(
    relay_env, finished, monkeypatch
) -> None:
    import aar.capture

    _, game_id = finished
    CliRunner().invoke(amaw_cli.app, ["publish", str(game_id), "--no-story"])
    monkeypatch.setattr(aar.capture, "capture_png",
                        lambda html, png: png.write_bytes(b"\x89PNG" + png.name.encode()))
    monkeypatch.setattr(aar.capture, "capture_mp4", lambda pages, mp4: None)

    result = CliRunner().invoke(amaw_cli.app, ["report", str(game_id), "--card", "--publish"])

    assert result.exit_code == 0, result.output
    assert relay_env.stories[str(game_id)]["story"]["result"]["headline"]
    cards = relay_env.cards[str(game_id)]
    assert sorted(cards) == list(range(1, len(cards) + 1)) and len(cards) >= 4
    assert cards[1] == b"\x89PNGcard-1.png"


def test_report_publish_before_the_game_is_published_says_so(relay_env, finished) -> None:
    _, game_id = finished
    result = CliRunner().invoke(amaw_cli.app, ["report", str(game_id), "--publish"])
    assert result.exit_code == 1
    assert "amaw publish" in result.output
