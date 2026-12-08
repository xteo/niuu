"""The agent registry file (LEX-3052): who titles a StandBy slide."""

from __future__ import annotations

import json
import os

import pytest

from volundr.adapters.outbound.json_agent_directory import JsonAgentDirectory, parse_agents


def _write(path, agents) -> None:
    path.write_text(json.dumps({"version": 1, "agents": agents}))


STEVE = {
    "handle": "steve",
    "displayName": "Steve",
    "session": "lexi-coordinator",
    "host": "thor",
    "role": "Lexi Flight lead",
    "aliases": ["Steve", "lexi-coordinator"],
    "icon": "lexi.ios-developer",
}


class TestDirectory:
    def test_finds_an_agent_by_its_session(self, tmp_path):
        path = tmp_path / "agents.json"
        _write(path, [STEVE, {"handle": "grace", "aliases": ["Grace"], "session": "hc"}])
        directory = JsonAgentDirectory(str(path))

        steve = directory.lookup("lexi-coordinator")
        assert (steve.agent_id, steve.display_name, steve.host) == ("steve", "Steve", "thor")
        assert steve.aliases == ("Steve", "lexi-coordinator")
        assert directory.lookup("hc").display_name == "Grace"  # first alias without a name
        assert directory.lookup("lex-3052-worker") is None

    def test_reads_the_file_again_when_it_changes(self, tmp_path):
        path = tmp_path / "agents.json"
        _write(path, [STEVE])
        directory = JsonAgentDirectory(str(path))
        assert directory.lookup("hc") is None

        _write(path, [STEVE, {"handle": "grace", "displayName": "Grace", "session": "hc"}])
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        assert directory.lookup("hc").display_name == "Grace"

    def test_a_file_that_goes_bad_raises(self, tmp_path):
        path = tmp_path / "agents.json"
        _write(path, [STEVE])
        directory = JsonAgentDirectory(str(path))
        path.write_text("{not json")
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        with pytest.raises(ValueError, match="cannot be read"):
            directory.lookup("lexi-coordinator")

    def test_an_empty_path_is_refused(self):
        with pytest.raises(ValueError, match="agents_path is empty"):
            JsonAgentDirectory("")


class TestParse:
    @pytest.mark.parametrize(
        ("data", "message"),
        [
            ([], "no 'agents' list"),
            ({"agents": {}}, "no 'agents' list"),
            ({"agents": ["x"]}, "not an object"),
            (
                {"agents": [{"handle": "a", "session": "s", "aliases": "A"}]},
                "aliases is not a list",
            ),
            ({"agents": [{"handle": "a", "session": "s"}]}, "needs handle, session"),
            ({"agents": [{"handle": "a", "displayName": "A"}]}, "needs handle, session"),
        ],
    )
    def test_malformed_registries_raise(self, data, message):
        with pytest.raises(ValueError, match=message):
            parse_agents(data, source="agents.json")

    def test_two_agents_on_one_session_raise(self):
        twice = [STEVE, {**STEVE, "handle": "steve-2"}]
        with pytest.raises(ValueError, match="belongs to both"):
            parse_agents({"agents": twice}, source="agents.json")
