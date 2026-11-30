import hashlib
import json
import threading
from contextlib import ExitStack
from pathlib import Path

import pytest

from autospan.api import Artifact
from autospan._core.evidence_store import LocalEvidenceStore


def test_short_test_and_step_ids_keep_paths_compact(tmp_path):
    store = LocalEvidenceStore(tmp_path, run_id="run")
    try:
        with store.scope(test_id="smoke"), store.step("capture"):
            with store.reserve_artifact(
                kind="trace", source="probe", name="data", suffix=".log"
            ) as reservation:
                # This temporary path took 64 characters in v1.0.0.
                assert len(reservation.path.relative_to(store.root).as_posix()) <= 64
                reservation.path.write_bytes(b"trace")
    finally:
        store.close()


def test_committed_name_stays_taken_after_file_is_moved(tmp_path):
    store = LocalEvidenceStore(tmp_path, run_id="run")
    try:
        for name, payload in (("Data", b"first"), ("data", b"second")):
            with store.reserve_artifact(kind="trace", source="probe", name=name) as reservation:
                reservation.path.write_bytes(payload)
            if payload == b"first":
                reservation.final_path.rename(tmp_path / "archived.log")
    finally:
        store.close()

    first, second = store.artifacts()
    assert first.path.name.casefold() != second.path.name.casefold()
    assert not first.path.exists()
    assert second.path.read_bytes() == b"second"


def test_overlapping_case_variants_keep_separate_manifest_artifacts(tmp_path):
    store = LocalEvidenceStore(tmp_path, run_id="run")
    expected = {}
    try:
        # Both paths are reserved before either file is published.
        with ExitStack() as stack:
            for name in ("Capture", "capture"):
                reservation = stack.enter_context(
                    store.reserve_artifact(kind="trace", source="probe", name=name, suffix=".log")
                )
                payload = name.encode()
                reservation.path.write_bytes(payload)
                expected[reservation.artifact_id] = payload
    finally:
        store.close()

    manifest = json.loads((store.root / "manifest.json").read_text(encoding="utf-8"))
    items = manifest["artifacts"]
    assert len(items) == len({item["path"].casefold() for item in items}) == 2
    assert {item["artifact_id"] for item in items} == expected.keys()
    for item in items:
        data = (store.root / item["path"]).read_bytes()
        assert data == expected[item["artifact_id"]]
        assert item["sha256"] == hashlib.sha256(data).hexdigest()


def test_long_scopes_use_bounded_paths_and_keep_original_context(tmp_path):
    test_name = "suite/" + "long-parametrized-name-" * 40
    step_name = " ".join(["Acquire diagnostic snapshots"] * 30)
    store = LocalEvidenceStore(tmp_path, run_id="run")
    try:
        with store.scope(test_id=test_name):
            with store.step(step_name):
                with store.reserve_artifact(
                    kind="trace",
                    source="debugger-adapter-" * 15,
                    name="very-long-hardware-diagnostic-" * 20,
                    suffix=".log",
                ) as reservation:
                    assert len(reservation.path.name) < 120
                    reservation.path.write_text("sample", encoding="utf-8")
    finally:
        store.close(outcome="passed")
    manifest = json.loads((store.root / "manifest.json").read_text())
    item = manifest["artifacts"][0]
    relative = Path(item["path"])
    assert len(relative.as_posix()) < 140
    assert item["context"]["test_id"] == test_name
    assert item["context"]["step_id"] == step_name
    assert (store.root / relative).read_text(encoding="utf-8") == "sample"


def test_long_artifact_names_round_trip_through_manifest(tmp_path):
    test_id = "suite::" + "long-parameter-" * 40
    step_id = "diagnostic-step-" * 40
    source = "debugger-adapter-" * 20
    name = "diagnostic-artifact-" * 20
    suffix = "." + "x" * 31  # Longest supported extension.
    expected = {}
    store = LocalEvidenceStore(tmp_path, run_id="run")
    try:
        # An explicit step label has no generated step UID to shorten its path.
        with store.scope(test_id=test_id, step_id=step_id):
            for index, label in enumerate([name + "A", name + "B", name + "A"]):
                with store.reserve_artifact(
                    kind="trace", source=source, name=label, suffix=suffix
                ) as reservation:
                    # The repeated name requires room for a collision suffix as
                    # well as the temporary filename used until commit.
                    assert len(reservation.path.relative_to(store.root).as_posix()) < 150
                    payload = f"capture {index}".encode()
                    reservation.path.write_bytes(payload)
                    expected[reservation.artifact_id] = payload
    finally:
        store.close()

    manifest = json.loads((store.root / "manifest.json").read_text(encoding="utf-8"))
    items = manifest["artifacts"]
    assert len(items) == len({item["path"] for item in items}) == 3
    assert len({item["artifact_id"] for item in items}) == 3
    for item in items:
        relative = Path(item["path"])
        assert not relative.is_absolute() and ".." not in relative.parts
        assert item["source"] == source
        assert item["context"]["test_id"] == test_id
        assert item["context"]["step_id"] == step_id
        assert item["context"]["step_uid"] is None
        assert item["complete"] is True
        assert (store.root / relative).read_bytes() == expected[item["artifact_id"]]


def test_evidence_accepts_arbitrary_artifact_formats(tmp_path):
    store = LocalEvidenceStore(tmp_path / "evidence", run_id="run")
    try:
        with store.scope(test_id="test_anything"):
            for suffix, fmt, payload in (
                (".capture", "native", b"capture"),
                (".pcapng", "pcapng", b"packet"),
                (".vendor", "mystery", b"???"),
            ):
                with store.reserve_artifact(
                    kind="traffic",
                    source="capture",
                    suffix=suffix,
                    format=fmt,
                ) as reservation:
                    reservation.path.write_bytes(payload)
    finally:
        store.close(outcome="passed")

    manifest = json.loads((tmp_path / "evidence" / "run" / "manifest.json").read_text())
    assert [item["format"] for item in manifest["artifacts"]] == ["native", "pcapng", "mystery"]
    assert all(item["sha256"] for item in manifest["artifacts"])


def test_failed_artifact_is_preserved_as_incomplete(tmp_path):
    store = LocalEvidenceStore(tmp_path / "evidence", run_id="run")
    try:
        try:
            with store.reserve_artifact(kind="debug", source="gdb", suffix=".log") as reservation:
                reservation.path.write_text("partial", encoding="utf-8")
                raise RuntimeError("capture failed")
        except RuntimeError:
            pass
    finally:
        store.close(outcome="failed")

    manifest = json.loads((tmp_path / "evidence" / "run" / "manifest.json").read_text())
    assert manifest["artifacts"][0]["complete"] is False


@pytest.mark.parametrize("scope", ["step", "artifact"])
@pytest.mark.parametrize(
    "original", [None, ValueError("operation"), KeyboardInterrupt("operation")]
)
def test_evidence_finalization_retains_original_failure(tmp_path, monkeypatch, scope, original):
    store = LocalEvidenceStore(tmp_path)
    event = store.event
    reporting = OSError("evidence disk failed")

    def fail_event(name, **attributes):
        if name in {"step_finished", "artifact_committed"}:
            raise reporting
        event(name, **attributes)

    expected = original if original is not None else reporting
    try:
        with monkeypatch.context() as patch:
            patch.setattr(store, "event", fail_event)
            manager = (
                store.step("operation")
                if scope == "step"
                else store.reserve_artifact(kind="trace", source="test", name="capture")
            )
            with pytest.raises(type(expected)) as failure:
                with manager as reservation:
                    if scope == "artifact":
                        reservation.path.write_bytes(b"trace")
                    if original is not None:
                        raise original
            assert failure.value is expected
            if original is not None:
                assert repr(reporting) in " ".join(original.__notes__)
        assert store.current_context.step_id is None
    finally:
        # Finalization must release the artifact reservation even after reporting fails.
        store.close(outcome="failed")


def test_native_evidence_keeps_protocol_neutral_metadata(tmp_path):
    store = LocalEvidenceStore(tmp_path / "evidence", run_id="run")
    try:
        with store.scope(test_id="scenario::capture"):
            cases = (
                (".capture", "native", "application/octet-stream", b"capture"),
                (".pcapng", "pcapng", "application/vnd.tcpdump.pcap", b"packet"),
                (".log", "text", "text/plain", b"stream input/output"),
                (".csv", "csv", "text/csv", b"t,current\n0,1.2\n"),
                (".bin", "raw", "application/octet-stream", b"\x00\x01"),
            )
            for suffix, fmt, media_type, payload in cases:
                with store.reserve_artifact(
                    kind="traffic",
                    source="device.capture",
                    suffix=suffix,
                    format=fmt,
                    media_type=media_type,
                    attributes={"channel": "logical-1"},
                    name="capture",
                ) as reservation:
                    reservation.path.write_bytes(payload)
    finally:
        store.close(outcome="passed")

    manifest = json.loads((tmp_path / "evidence" / "run" / "manifest.json").read_text())
    assert {item["format"] for item in manifest["artifacts"]} == {
        "native",
        "pcapng",
        "text",
        "csv",
        "raw",
    }
    assert all(item["kind"] == "traffic" for item in manifest["artifacts"])
    assert all(item["attributes"]["channel"] == "logical-1" for item in manifest["artifacts"])
    assert all(item["context"]["test_id"] == "scenario::capture" for item in manifest["artifacts"])


def test_concurrent_readable_artifact_names_are_unique(tmp_path):
    store = LocalEvidenceStore(tmp_path / "evidence", run_id="run")
    barrier = threading.Barrier(8)
    errors = []

    def worker(index):
        try:
            with store.reserve_artifact(
                kind="traffic",
                source="stream.port",
                suffix=".log",
                format="text",
                name="exchange",
            ) as reservation:
                barrier.wait(timeout=2.0)
                reservation.path.write_text(str(index), encoding="utf-8")
        except BaseException as exc:  # assertion below reports worker failures
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3.0)
        assert not errors
        assert all(not thread.is_alive() for thread in threads)
        paths = [artifact.path for artifact in store.artifacts()]
        assert len(paths) == 8
        assert len(set(paths)) == 8
        assert {path.read_text(encoding="utf-8") for path in paths} == {str(i) for i in range(8)}
    finally:
        store.close(outcome="passed")


def test_artifact_suffix_cannot_escape_evidence_directory(tmp_path):
    import pytest

    store = LocalEvidenceStore(tmp_path / "evidence", run_id="run")
    try:
        with pytest.raises(ValueError, match="path separators"):
            with store.reserve_artifact(
                kind="traffic",
                source="capture",
                suffix="/../../escape.bin",
            ):
                pass
    finally:
        store.close(outcome="passed")


def test_store_refuses_close_with_active_artifact_reservation(tmp_path):
    store = LocalEvidenceStore(tmp_path / "evidence", run_id="run")
    manager = store.reserve_artifact(kind="traffic", source="capture", suffix=".bin", name="active")
    reservation = manager.__enter__()
    try:
        reservation.path.write_bytes(b"partial")
        import pytest

        with pytest.raises(RuntimeError, match="active artifact reservation"):
            store.close(outcome="failed")
    finally:
        manager.__exit__(None, None, None)
        store.close(outcome="passed")


def test_concurrent_attach_file_returns_its_own_artifact(tmp_path: Path) -> None:
    store = LocalEvidenceStore(tmp_path / "evidence", run_id="run")
    source_a = tmp_path / "a.log"
    source_b = tmp_path / "b.log"
    source_a.write_text("A", encoding="utf-8")
    source_b.write_text("B", encoding="utf-8")
    barrier = threading.Barrier(2)
    returned: list[Artifact] = []
    guard = threading.Lock()

    def attach(source_path: Path) -> None:
        barrier.wait()
        artifact = store.attach_file(
            source_path,
            kind="traffic",
            source="stream.device",
            name="session",
            format="text",
            media_type="text/plain",
        )
        with guard:
            returned.append(artifact)

    threads = [
        threading.Thread(target=attach, args=(source_a,)),
        threading.Thread(target=attach, args=(source_b,)),
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=1.0)
            assert not thread.is_alive()
        assert len(returned) == 2
        assert len({item.artifact_id for item in returned}) == 2
        assert {item.path.read_text(encoding="utf-8") for item in returned} == {"A", "B"}
    finally:
        store.close(outcome="passed")
