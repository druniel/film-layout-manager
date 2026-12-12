import os
import json
import copy
import tempfile
from pathlib import Path
from typing import Any

TRANSIENT_STATE_KEYS = ("preserve_recovery", "conflict_detected", "draft_invalidated", "post_uncertain", "uncertain_draft_id", "persist_failed", "existing_recoverable_draft", "restore_failed")

def clean_persisted_state(state: dict[str, Any]) -> dict[str, Any]:
    return {k: copy.deepcopy(v) for k, v in state.items() if k not in TRANSIENT_STATE_KEYS}

def extract_recovery_owner(state: dict[str, Any]) -> dict[str, Any]:
    raw_payload = state.get("payload")
    if isinstance(raw_payload, dict):
        payload_copy = {str(k): list(v) for k, v in raw_payload.items() if isinstance(v, list)}
    else:
        payload_copy = raw_payload
    return {"operation_id": state.get("operation_id"), "api_url": state.get("api_url"), "homepage": state.get("homepage"), "source_id": state.get("source_id"), "draft_id": state.get("draft_id"), "payload": payload_copy}

def save_recovery_file_atomic(file_path: Path, state: dict[str, Any], already_clean: bool = False ) -> None:
    clean_state = state if already_clean else clean_persisted_state(state)
    payload_text = json.dumps(clean_state, ensure_ascii=False, separators=(",", ":"))
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=str(file_path.parent), prefix=f"{file_path.stem}_", suffix=".tmp", delete=False) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(payload_text)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(str(tmp_path), str(file_path))
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    
def _is_valid_map_and_snaps(data: dict[str, Any], rec_payload: dict[str, Any], rec_done: list[int]) -> bool:
    rec_map = data.get("section_map")
    in_flight_sec = data.get("in_flight_section")
    if rec_map is not None:
        if not isinstance(rec_map, dict) or set(rec_map.keys()) != set(rec_payload.keys()):
            return False
        map_vals = list(rec_map.values())
        if not all(type(sid) is int and sid > 0 for sid in map_vals) or len(set(map_vals)) != len(map_vals):
            return False
        if not all(sid in map_vals for sid in rec_done):
            return False
    if in_flight_sec is not None:
        if not (type(in_flight_sec) is int and in_flight_sec > 0) or in_flight_sec in rec_done:
            return False
        if isinstance(rec_map, dict) and in_flight_sec not in rec_map.values():
            return False
    for snap_key in ("section_snapshots", "completed_snapshots"):
        snap_dict = data.get(snap_key)
        if snap_dict is not None:
            if not isinstance(snap_dict, dict) or not all(isinstance(k, str) and isinstance(v, dict) for k, v in snap_dict.items()):
                return False
    return True

def is_same_recovery_owner(state_a: Any, state_b: Any) -> bool:
    if not isinstance(state_a, dict) or not isinstance(state_b, dict):
        return False
    op_a = state_a.get("operation_id")
    op_b = state_b.get("operation_id")
    if isinstance(op_a, str) and op_a.strip() and isinstance(op_b, str) and op_b.strip():
        return op_a == op_b
    return (str(state_a.get("api_url", "")).strip().rstrip("/") == str(state_b.get("api_url", "")).strip().rstrip("/") and state_a.get("homepage") == state_b.get("homepage") and state_a.get("source_id") == state_b.get("source_id") and state_a.get("draft_id") == state_b.get("draft_id") and state_a.get("payload") == state_b.get("payload"))

def is_valid_recovery_data(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    op_id = data.get("operation_id")
    if op_id is not None and (not isinstance(op_id, str) or not op_id.strip()):
        return False
    rec_url = data.get("api_url")
    rec_hp = data.get("homepage")
    rec_draft = data.get("draft_id")
    rec_source = data.get("source_id")
    rec_payload = data.get("payload")
    rec_done = data.get("completed_sections")
    post_in_flight = data.get("post_in_flight", False)

    if rec_hp not in ("cz", "sk") or not isinstance(rec_url, str) or not rec_url.strip():
        return False
    if not (type(rec_source) is int and rec_source > 0) or type(post_in_flight) is not bool:
        return False
    if not isinstance(rec_payload, dict) or not rec_payload or not isinstance(rec_done, list):
        return False
    if not all(type(sid) is int and sid > 0 for sid in rec_done):
        return False
    for cat_key, f_list in rec_payload.items():
        if not isinstance(cat_key, str) or not cat_key.strip() or not isinstance(f_list, list):
            return False
        if not all(type(fid) is int and fid > 0 for fid in f_list) or len(f_list) != len(set(f_list)):
            return False
    if post_in_flight:
        if rec_draft is not None or rec_done or data.get("section_map") is not None or data.get("in_flight_section") is not None:
            return False
    elif not (type(rec_draft) is int and rec_draft > 0 and rec_draft != rec_source):
        return False
    prev_rec = data.get("previous_recovery")
    if prev_rec is not None:
        if not post_in_flight:
            return False
        if not isinstance(prev_rec, dict) or "previous_recovery" in prev_rec or not is_valid_recovery_data(prev_rec):
            return False
    return _is_valid_map_and_snaps(data, rec_payload, rec_done)

def has_nested_recovery_backup(state: Any) -> bool:
    return isinstance(state, dict) and bool(state.get("post_in_flight")) and isinstance(state.get("previous_recovery"), dict)

def select_confirmed_backup(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict) or not is_valid_recovery_data(state):
        raise ValueError("Původní záznam obnovy má neplatný formát; nahrazení bylo zablokováno.")
    if has_nested_recovery_backup(state):
        raise ValueError(
            "Nelze zahájit další nový přenos, dokud není vyřešen předchozí neověřený pokus se zálohou rozpracovaného přenosu. "
            "Nejprve zkontrolujte stav v CMS a zvolte 'Dokončit přenos' nebo 'Vrátit původní přenos'."
        )
    clean_backup = clean_persisted_state(state)
    clean_backup.pop("previous_recovery", None)
    return clean_backup