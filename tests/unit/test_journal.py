from eol.agent.journal import Journal


def test_journal_is_idempotent_ordered_and_durable(tmp_path):
    p = tmp_path / "st.db"
    j = Journal(p)
    j.begin_job("J1", "MA-1-00001", "MA-1", "MA-1@2", [{"id": "scan"}], {"job_id": "J1"})
    row = {"job_id": "J1", "step_id": "winding", "attempt": 1, "value": 0.09}
    assert j.result(row) is True
    assert j.result(row) is False  # same key: ignored
    j.close_job("J1", "pass")
    assert [k for _, _, k, _ in j.pending()] == ["open", "result", "close"]
    j.close()

    again = Journal(p)  # a restarted process sees everything
    seqs = [s for s, *_ in again.pending()]
    again.mark_synced(seqs[:2])
    assert [k for _, _, k, _ in again.pending()] == ["close"]
    assert again.open_jobs() == []
    assert again.next_counter("tag") == 1 and again.next_counter("tag") == 2


def test_open_jobs_after_crash(tmp_path):
    j = Journal(tmp_path / "st.db")
    j.begin_job("J7", "FC-2-00003", "FC-2", "FC-2@3", [{"id": "scan"}], {"job_id": "J7"})
    j.result({"job_id": "J7", "step_id": "scan", "attempt": 1})
    jobs = Journal(tmp_path / "st.db").open_jobs()
    assert [x["job_id"] for x in jobs] == ["J7"]
