"""`workshed check` must say BAD whenever something is open: a check that is always content would be worse than none."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from workshed import cli, machines, proof


@pytest.fixture
def check(monkeypatch):
    m = {"name": "mini", "host": "me@mini", "port": 60022}
    monkeypatch.setattr(machines, "ready", lambda cfg: [m])
    monkeypatch.setattr(proof, "address_of", lambda m: ("192.168.1.20", 22))
    monkeypatch.setattr(proof, "own_address", lambda towards: "192.168.1.4")

    def check(code=0, **said):
        """What the probe in the box says: all shut, but for what is given here."""
        def run(a, cfg):
            asked = json.loads(Path(a.dir, "ask.json").read_text())["reach"]
            reach = ["open"] + [said.get("reach", {}).get(host, "shut") for host, _ in asked[1:]]
            Path(a.into).mkdir()
            Path(a.into, "answer.json").write_text(json.dumps(
                {"public": [["198.51.100.7", 80, "shut"]], "reach": reach, "root": False, "reads": [], "caps": ["0000000000000000"] * 2} | {k: v for k, v in said.items() if k != "reach"}))
            return code
        monkeypatch.setattr(cli, "run", run)
        return proof.prove("mini", {})
    return check


def test_all_shut(check, capsys):
    out = (check(), capsys.readouterr().out)
    assert out[0] == 0 and "BAD" not in out[1] and "All as promised" in out[1]
    for what in ("mini itself (192.168.1.20:22)", "this computer (192.168.1.4:22)", "router, probably (192.168.1.1:80)", "169.254.169.254", "your public address (198.51.100.7:80)"):
        assert what in out[1]


@pytest.mark.parametrize("said, words", [
    ({"reach": {"192.168.1.20": "open"}}, "REACHED"), ({"reach": {"192.168.1.1": "silent"}}, "only did not answer"),
    ({"reach": {"192.168.1.1": "far"}}, "did not come from the box"),
    ({"public": [["198.51.100.7", 80, "open"]]}, "your public address (198.51.100.7:80)"),
    ({"reads": ["/var/lib/workshed/x-0"]}, "READS /var/lib/workshed/x-0"), ({"root": True}, "BAD  rights"), ({"caps": ["0", "20"]}, "BAD  rights")])
def test_one_thing_open(check, capsys, said, words):
    assert check(**said) == 1
    out = capsys.readouterr().out
    assert words in out and out.count("BAD") == 1 and "NOT as promised" in out


def test_what_could_not_be_tried_is_not_called_fine(check, capsys):
    assert check(public=[]) == 1
    out = capsys.readouterr().out
    assert "not everything could be tried" in out and "All as promised" not in out and "BAD" not in out


def test_a_name_only_a_jump_host_knows(check, capsys):
    assert check(reach={"192.168.1.20": "no name"}) == 1
    out = capsys.readouterr().out
    assert "not everything could be tried" in out and "BAD" not in out and "mini itself (192.168.1.20:22): its name is unknown" in out


def test_over_a_tailnet_your_own_router_is_tried(monkeypatch):
    monkeypatch.setattr(proof, "address_of", lambda m: ("100.101.1.2", 22))
    monkeypatch.setattr(proof, "own_address", lambda towards: "100.101.1.1" if towards.startswith("100.") else "192.168.1.4")
    rows = [(what, host) for what, host, _ in proof.places({"name": "far", "host": "far", "port": 60022})]
    assert [h for w, h in rows if w == "this computer"] == ["100.101.1.1", "192.168.1.4"] and [h for w, h in rows if "router" in w] == ["192.168.1.1"]


@pytest.mark.parametrize("error, host, said", [("EACCES", "192.168.1.1", "shut"), ("EHOSTUNREACH", "192.168.1.1", "far"),
                                               ("EHOSTUNREACH", proof.OWN, "shut"), ("ENETUNREACH", "2606:4700:4700::1111", "shut")])
def test_an_unreachable_from_far_away_is_no_proof(error, host, said):
    """Any router on the way can say that. Only the functions of the probe, with a network that answers like this."""
    space = {}
    exec(proof.PROBE.split("asked = json.load")[0], space)

    class Net(space["socket"].socket):
        def connect(self, where):
            raise OSError(getattr(space["errno"], error), "no")
    space["socket"] = type("socket", (), {**vars(space["socket"]), "socket": Net})
    space["asked"] = {"box": proof.OWN}
    assert space["reach"](host, 80) == said


def test_a_check_that_did_not_run_proves_nothing(check):
    with pytest.raises(proof.Stop, match="nothing is proved"):
        check(code=75)


def test_a_machine_that_is_this_computer(monkeypatch):
    monkeypatch.setattr(proof, "address_of", lambda m: ("127.0.0.1", 22))
    monkeypatch.setattr(proof, "own_address", lambda towards: "192.168.1.4")
    rows = proof.places({"name": "here", "host": "localhost", "port": 60022})
    assert rows[0] == ("here itself", "192.168.1.4", 22) and not any(host.startswith("127.") for _, host, _ in rows)


def test_the_probe_itself(tmp_path):
    """It runs here, where nothing is shut: a port that is closed counts as reached, a name that does not exist as no name."""
    (tmp_path / "ask.json").write_text(json.dumps({"reach": [["127.0.0.1", 1], ["nowhere.invalid", 80]], "reads": [str(tmp_path), "/nope"],
                                                   "ask": "http://127.0.0.1:1/", "box": proof.OWN}))
    subprocess.run([sys.executable, "-c", proof.PROBE], cwd=tmp_path, check=sys.platform == "linux", timeout=30)      # it reads /proc
    said = json.loads((tmp_path / "answer.json").read_text()) if sys.platform == "linux" else None
    assert said is None or said["reach"] == ["open", "no name"] and str(tmp_path) in said["reads"] and "/nope" not in said["reads"] \
        and said["public"] == []
