"""MCP tools moved unchanged from mcp_skv.py."""
from __future__ import annotations
import hashlib
import json

import contextvars
from typing import Any, Optional, Union

_HAD_FIRST_TURN = contextvars.ContextVar("skv_mcp_had_first_turn", default=False)
_DUP_STEP1 = contextvars.ContextVar("skv_mcp_dup_step1", default=False)


def bind(ns):
    """Copy mcp_skv globals these bodies name, without replacing locals."""
    import types as _types
    g = globals()
    codes = []

    def walk(code):
        codes.append(code)
        for c in code.co_consts:
            if isinstance(c, type(code)):
                walk(c)

    for k, v in list(g.items()):
        if k in ("bind", "register"):
            continue
        if isinstance(v, _types.FunctionType) and getattr(v, "__module__", None) == __name__:
            walk(v.__code__)
        elif isinstance(v, type) and getattr(v, "__module__", None) == __name__:
            for attr in v.__dict__.values():
                if isinstance(attr, _types.FunctionType):
                    walk(attr.__code__)
    for v in _RAW.values():
        if isinstance(v, _types.FunctionType):
            walk(v.__code__)
    need = set()
    for code in codes:
        need.update(code.co_names)
    for n in need:
        if n in g or n not in ns:
            continue
        g[n] = ns[n]


def _context_hits(q, hits):
    """Parents for this turn only. Ranking already happened. Failures keep the hits."""
    try:
        from app.search_pack import present_context_hits
        uid = ""
        try:
            uid, _chain = _turn_user_and_chain()
        except Exception:
            uid = ""
        rows = present_context_hits(uid or "", hits, query=q or "")
        try:
            from app import worker_turn as _wt
            if _wt.is_worker_active():
                _w = _wt.current_worker() or {}
                rows = _wt.filter_hits_for_worker(
                    rows,
                    uid=uid or str(_w.get("uid") or ""),
                    active_project=str(_w.get("project") or ""),
                    chain_id=str(_w.get("chain_id") or ""),
                )
        except Exception:
            pass
        try:
            from app.shown_recent import filter_shown
            rows = filter_shown(rows)
        except Exception:
            pass
        return q, rows
    except Exception:
        return q, hits


def _turn_hits(user_message, query, search_as, lines, sensitive_list, compact=False):
    """One /search, or the active-state slice. No extra search_as forms are invented."""
    q = _SCRUB.scrub((query or user_message or "")[:500], sensitive_list)
    tc = _TC
    if tc is None or not hasattr(tc, "followup_plan"):
        if tc is not None and hasattr(tc, "search_as_skip") and tc.search_as_skip(search_as):
            return "", []
        if str(search_as or "").strip() == "-":
            return "", []
        return _context_hits(q, _hits(q, 8, lines, turn_context=True, search_as=search_as))
    tc.set_plan({})
    conn = None
    echoes = set()
    try:
        multi = bool(tc.is_multi(user_message or ""))
        conn = _udb()
        recent = []
        if conn is not None:
            recent, echoes = tc.recent_from_conn(conn, user_message or "")
        plan = tc.followup_plan(user_message or "", search_as, recent)
        if plan.get("mode") == "plain" and query and not tc.is_short(user_message or ""):
            plan = dict(plan)
            plan["query"] = (query or "")[:500]
        tc.set_plan(plan)
        try:
            from app import turn_diet17 as _d17
            plan = _d17.overlay(plan, user_message or "", search_as, conn)
            tc.set_plan(plan)
        except Exception as _exc:
            print("[17c] overlay skipped: %s" % type(_exc).__name__, flush=True)
        mode = plan.get("mode")
        if mode == "auto_skip":
            try:
                from app import turn_diet17 as _d17
                _d17.log_skip(plan.get("skip_reason") or "empty", user_message or "")
                return _context_hits("", _d17.board_hits(conn))
            except Exception as _exc:
                print("[17c] skip pack skipped: %s" % type(_exc).__name__, flush=True)
                return "", []
        if mode == "directive":
            try:
                from app import turn_diet17 as _d17
                _d17.log_skip(plan.get("skip_reason") or "directive", user_message or "")
                return _context_hits("", _d17.directive_hits(conn))
            except Exception as _exc:
                print("[17c] directive pack skipped: %s" % type(_exc).__name__, flush=True)
                return "", []
        if mode == "skip":
            return "", []
        if mode == "slice":
            hits = tc.active_slice(conn, plan.get("task_hint") or "") if conn is not None else []
            if tc.slice_keeps(plan, hits):
                return _context_hits("", hits)
            # No doing row: keep the short line as the query. The previous line
            # stays in the context list. Replacing the query dropped hits.
            q = _SCRUB.scrub((user_message or "")[:500], sensitive_list)
            ctx = list(plan.get("context") or [])[:2]
            search_as = []
            skip_merge = False
        else:
            skip_merge = mode == "deictic"
            if mode == "plain" and _is_low(user_message) and not (plan.get("query") or "").strip() and not plan.get("search_as"):
                return q, []
            q = _SCRUB.scrub((plan.get("query") or q or "")[:500], sensitive_list)
            search_as = plan.get("search_as") or []
            ctx = list(plan.get("context") or [])
        if not (q or "").strip() and not search_as:
            return q, []
        try:
            from app import search_stats as _ss
            _ss.set_turn_query(query=q, search_as=search_as)
        except Exception:
            pass
        hits = _hits(q, 8, lines, turn_context=True, search_as=search_as, context=ctx)
        try:
            if not skip_merge:
                hits, echoes = tc.merge_status_newest(hits, user_message or "", conn, ctx, echoes)
            topic = q if tc.is_short(user_message or "") else (user_message or q)
            layers = tc.layer_from_conn(conn, topic) if conn is not None else []
            extra = []
            if multi and conn is not None:
                best = ""
                for h in hits:
                    eid = h.get("event_id") or ""
                    sid = str(eid).split("::")[-1]
                    if eid not in echoes and sid not in echoes:
                        best = eid
                        break
                if best:
                    extra = tc.neighbours(conn, best, topic)
            limit = tc.PACK_RANK if (hasattr(tc, "pack_2400_enabled") and tc.pack_2400_enabled()) else 5
            hits = tc.rank(list(hits) + layers + extra, topic, echoes, multi, limit=limit)
            if plan.get("recency_h"):
                hits = tc.rerank_recency(hits, q, plan["recency_h"])
        except Exception as exc:
            print("[turn] context rank skipped: %s" % type(exc).__name__, flush=True)
        return _context_hits(q, hits)
    except Exception as exc:
        print("[turn] context expand skipped: %s" % type(exc).__name__, flush=True)
        return _context_hits(q, _hits(q, 8, lines, turn_context=True, search_as=search_as))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _seal_recaps(recap, session_id: str = "mcp", sensitive: str = "", agent_token: str = "", duty: str = "", duty_reason: str = "") -> dict:
    """Single-call mode: save each recap item. A journal-valid seal is not minted again.
    Missing, repeated or fabricated: still save, mark unsealed_gap, and a backfill seal may be issued.
    The backfill does not clear the duty."""
    items = [x for x in _parse_recap(recap) if x[1] or x[2]][:5]
    sens = [x.strip() for x in (sensitive or "").split("|") if x.strip()]
    t = _tr(); seals, ids, errs, dup = [], [], [], []
    resps, mts, smark = [], [], ""
    if _RECAP_REM_ON and items:   # same [PROFILE ✗] seal mark as the draft path (overdue profile duty)
        try:
            pc = _req("POST", "/profile/precheck", _uid_body({"profile": None, "profile_review": None, "has_l2": False}))
            smark = (pc.get("seal_mark") or "") if isinstance(pc, dict) else ""
        except Exception:
            smark = ""
    sg = _gap_mod()
    user = _caller_id() or ""
    note = {"results": [], "unsealed_gaps": 0, "unsealed_gaps_total": 0, "duty": None, "scope": ""}
    if sg is not None and items:
        try:
            note = sg.observe(user, agent_token or "", [{"ref": ref, "text": a} for ref, _u, a in items], duty=duty, duty_reason=duty_reason)
        except Exception:
            note = note
    results = list(note.get("results") or [])
    for idx, (ref, u, a) in enumerate(items):
        m = re.search(r"t?(\d{1,7})u?", ref or ""); rn = int(m.group(1)) if m else 0
        cl = results[idx] if idx < len(results) else {}
        clean = cl.get("clean")
        if clean is None:
            clean = re.sub(r"\n?🔐?\s*SKV\s*\|\s*#[^\n]*", "", a or "").rstrip()
        old = _rs_get(rn) if rn else None
        if old:
            sn, code, eid = old
            code = code or ((t.get("last_final") or "").split("·")[1][:4] if "·" in (t.get("last_final") or "") else "")
            s = SEAL_CODE_FMT.format(n=int(sn), c=code) if code else SEAL_FMT.format(n=int(sn))
            dup.append({"ref": ref, "seal": s, "event_id": _sid(eid) if eid else None, "note": "already sealed (draft/answer or an earlier recap): not saved or sealed again"})
            continue
        if cl.get("status") == "ok" and cl.get("n") and cl.get("code"):
            sn, code = int(cl["n"]), str(cl.get("code") or "")
            eid_have = str(cl.get("event_id") or "")
            s = SEAL_CODE_FMT.format(n=sn, c=code)
            if eid_have and rn and _rs_other_owner(rn, sn, eid_have):
                # stale seal of a previous ref (single-call): this is a NEW turn, save it and mint a fresh seal
                sn = _seal_next(False)
                code = _seal_code(user, sn, clean)
                seal = SEAL_CODE_FMT.format(n=sn, c=code) + ((" " + smark) if smark else "")
                via = "recap_new"
            else:
                if eid_have:
                    dup.append({"ref": ref, "seal": s, "event_id": _sid(eid_have), "note": "journal seal already on this answer: not saved or sealed again"})
                    _rs_put(rn, sn, code, eid_have)
                    continue
                seal = s + ((" " + smark) if smark else "")
                via = "recap"
        else:
            sn = _seal_next(False)
            code = _seal_code(user, sn, clean)
            seal = SEAL_CODE_FMT.format(n=sn, c=code) + ((" " + smark) if smark else "")
            via = "unsealed_backfill"
        body = _uid_body({"query": (u or "")[:8000], "response": (clean[:30000] + "\n" + seal), "session_id": session_id or "mcp",
                          "self_check": True, "sensitive": sens})
        body["client_key"] = "r-" + uuid.uuid4().hex
        d = _req("POST", "/remember", body)
        e = (d.get("event_id") or ((d.get("saved") or [""])[0])) if isinstance(d, dict) and d.get("ok") is not False else ""
        if not e:
            errs.append(ref or (u or "")[:40]); continue
        ids.append(_sid(e)); seals.append({"ref": ref or None, "seal": seal, "event_id": _sid(e), "unsealed_gap": via == "unsealed_backfill"})
        if isinstance(d, dict): resps.append(d)
        _rs_put(rn, sn, code, e)
        t["last_user"] = u; t["last_eid"] = e; t["saved_t"] = _time.time(); t["seal"] = sn; t["last_final"] = clean + "\n" + seal; t["verdict"] = "pass"
        if sg is not None:
            try:
                if via == "recap":
                    sg.attach_event(user, sn, cl.get("text_hash") or "", e)
                else:
                    sg.record_issued(user, sn, code, clean, e, via=via, scope_key=note.get("scope") or "")
            except Exception:
                pass
        try:
            mt = _tw_turn(True, sn, (rn, rn) if rn else 0)
            if mt and _RECAP_REM_ON: mts.append(mt)
            elif mt: seals[-1]["duty"] = mt
        except Exception:
            pass
    _tw_cover([m.group(1) for m in (re.search(r"t(\d{1,7})u", r or "") for r, _u, _a in items) if m])
    out = {"recap_saved": len(ids), "recap_event_ids": ids}
    allp = seals + dup
    if allp:
        out["seal"] = allp[-1]["seal"]; out["seal_for"] = allp[-1]["ref"]; out["recap_seals"] = allp
    if dup: out["recap_already_sealed"] = [x["ref"] for x in dup]
    if errs: out["recap_failed"] = errs
    if not items: out["recap_error"] = "recap is empty or unreadable: pass a JSON list of {ref,user,answer}"
    if _RECAP_REM_ON:
        try:
            du, pr = _recap_duties(resps, mts)
            out["_duties"] = du; out["_prof"] = pr; out["_n_sealed"] = len(seals)
        except Exception:
            pass
    out["unsealed_gaps"] = int(note.get("unsealed_gaps") or 0)
    out["unsealed_gaps_total"] = int(note.get("unsealed_gaps_total") or 0)
    if note.get("duty"):
        out["_duties"] = [note["duty"]] + list(out.get("_duties") or [])
        out["_n_sealed"] = out.get("_n_sealed") or 0
    return out


def _recap_already(n):
    """True when this client ref was already covered or is at or behind the saved cursor."""
    if not n:
        return False
    try:
        k = _tw_key()
        c = _tw_cov_db()
    except Exception:
        return False
    try:
        if c.execute("select 1 from tw_cov where k=? and ref=?", (k, int(n))).fetchone():
            return True
        last = c.execute("select last_ref from tw_ref where k=?", (k,)).fetchone()
        return bool(last and int(last[0] or 0) >= int(n))
    except Exception:
        return False
    finally:
        try:
            c.close()
        except Exception:
            pass


def _save_recaps(recap, session_id: str = "mcp", sensitive: str = "", agent_token: str = "", duty: str = "", duty_reason: str = "") -> dict:
    """missed_turns duty: save one-line recaps (topic=recap). Each answer is also checked against the seal journal.
    A gap is marked in the seal sidecar. The topic stays recap."""
    items = [x for x in _parse_recap(recap) if x[1] or x[2]][:20]
    sens = [x.strip() for x in (sensitive or "").split("|") if x.strip()]
    ids, errs, dup, seen = [], [], [], set()
    fresh = []
    for ref, u, a in items:
        m = re.search(r"t(\d{1,7})u", ref or "")
        n = int(m.group(1)) if m else 0
        if n and (n in seen or _recap_already(n)):
            dup.append(ref)
            continue
        if n:
            seen.add(n)
        fresh.append((ref, u, a))
    for ref, u, a in fresh:
        q = "[recap%s] %s" % ((" " + ref) if ref else "", u[:600])
        body = _uid_body({"query": q, "response": a[:1200], "topic": "recap", "session_id": session_id or "mcp", "sensitive": sens})
        d = _req("POST", "/remember", body)
        e = (d.get("event_id") or ((d.get("saved") or [""])[0])) if isinstance(d, dict) and d.get("ok") is not False else ""
        if e: ids.append(_sid(e))
        else: errs.append(ref or u[:40])
    _tw_cover([m.group(1) for m in (re.search(r"t(\d{1,7})u", r or "") for r, _u, _a in fresh) if m])
    out = {"recap_saved": len(ids), "recap_event_ids": ids}
    if dup: out["recap_already_saved"] = dup
    if errs: out["recap_failed"] = errs
    if not items: out["recap_error"] = "recap is empty or unreadable: pass a JSON list of {ref,user,answer}"
    sg = _gap_mod()
    if sg is not None:
        try:
            note = sg.observe(_caller_id() or "", agent_token or "", [{"ref": ref, "text": a} for ref, _u, a in items if (a or "").strip()], duty=duty, duty_reason=duty_reason, close_refs=bool(len(ids) > 0))
            out["unsealed_gaps"] = int(note.get("unsealed_gaps") or 0)
            out["unsealed_gaps_total"] = int(note.get("unsealed_gaps_total") or 0)
            if note.get("duty"):
                out["_gap_duty"] = note["duty"]
        except Exception:
            pass
    return out


def turn(user_message: str, draft: str = "", query: str = "", session_id: str = "mcp", event_id: str = "",
         duty: str = "", duty_reason: str = "", task_done: bool = False, critical: str = "", lines: str = "",
         l1_summary: str = "", l2_summary: str = "", source_event_ids: str = "", sensitive: str = "",
         compact: bool = False, answer: str = "", draft_summary: str = "", profile: Union[list, str] = "", profile_review: Union[dict, str] = "",
         msg_ref: str = "", note: str = "-", recap: Union[list, str] = "", verbose: bool = False, search_as: Union[list, str] = "",
         agent_token: str = "", context_state: str = "normal", kind: str = "", l1_task: str = "",
         const_ack: bool = False, ack: str = "", context_reset: bool = False,
         context_compressed_at: str = "", compressed: bool = False, used_fact_ids: str = "",
         context_compacted: bool = False, last_seal: str = "", when: Union[dict, str] = "",
         used_ids: Optional[Union[str, list]] = None, reminder_status: str = "", associations: str = "",
         l1_ok: bool = False, l1_edit: str = "", l2_ok: bool = False, l2_edit: str = "",
         duty_status: str = "", l1_action: str = "", l2_action: str = "",
         duty_ack: str = "", unsealed_ack: str = "", urgent_context: str = "",
         map_update: str = "", letter: Union[list, str, dict] = "", ctx_tag: str = "", turn_nonce: str = "",
         audit_nonce: str = "") -> str:
    """Skill+hook (never compressed in chat). Call turn before every user-visible reply.
    compressed=true (or context_reset=true) ONLY after context compaction, not on normal turns.
    Loop: check facts (search more if thin), close duty_now, put hits in used_ids, end with the seal.
    Echo turn_nonce from step 1 on step 2. Do not strip or shorten this response in a wrapper:
    the seal flags are the protocol check, and a withheld seal means return the recovery pack.
    note: remind <when> <text> / remind done <id>. recap=[{ref,user,answer}]. map_update updates active project map."""
    # Backwards-compatible: accept and ignore legacy compact parameter.
    compact = False
    _echo_tok = None
    _worker_tok = None
    _is_worker = False
    try:
        if callable(globals().get("_room_src")):
            _room_src()
        from app import worker_turn as _wt
        _wctx = None
        if str(agent_token or "").strip():
            if _room_local():
                _w_uid, _w_ch = "", ""
                try:
                    _w_uid, _w_ch = _turn_user_and_chain()
                except Exception:
                    _w_uid, _w_ch = _caller_id() or "", ""
                _w_info = None
                _w_conn = None
                try:
                    _k_fn = globals().get("_active_key") or globals().get("_api_key")
                    _raw_k = _k_fn() if callable(_k_fn) else ""
                    if _raw_k:
                        from app.room.bridge import lookup_key as _lk, open_account as _oa
                        _w_info = _lk(_raw_k)
                        if isinstance(_w_info, dict) and _w_info.get("user_id"):
                            _w_conn = _oa(_w_info)
                except Exception:
                    _w_info = None
                    _w_conn = None
                if not isinstance(_w_info, dict):
                    _w_info = {"user_id": _w_uid, "chain_id": _w_ch, "key_id": ""}
                if _w_conn is None:
                    try:
                        _w_conn = _udb()
                    except Exception:
                        _w_conn = None
                try:
                    _wctx = _wt.resolve_worker(
                        agent_token=agent_token or "",
                        info=_w_info,
                        conn=_w_conn,
                    )
                finally:
                    if _w_conn is not None:
                        try:
                            _w_conn.close()
                        except Exception:
                            pass
            else:
                _rm = _req("GET", "/room/agent/mode", params={"agent_token": agent_token or ""})
                if isinstance(_rm, dict) and _rm.get("is_worker"):
                    _w_uid, _w_ch = "", ""
                    try:
                        _w_uid, _w_ch = _turn_user_and_chain()
                    except Exception:
                        _w_uid, _w_ch = _caller_id() or "", ""
                    _wctx = {
                        "is_worker": True,
                        "actor_id": str(_rm.get("actor_id") or ""),
                        "uid": _w_uid,
                        "chain_id": _w_ch,
                        "turn_mode": "worker",
                        "project": "",
                    }
        if isinstance(_wctx, dict) and _wctx.get("is_worker"):
            _is_worker = True
            try:
                from app import board as _bd
                _wu = str(_wctx.get("uid") or "")
                _wc = str(_wctx.get("chain_id") or "")
                if _wu:
                    _wp = _bd.detect_project(
                        _wu, user_message or "", search_as or "", note or "-",
                        _bd.session_project(_wu, session_id or "mcp", chain_id=_wc or None),
                        chain_id=_wc or None,
                    )
                    if _wp:
                        _wctx["project"] = _wp
            except Exception:
                pass
            _worker_tok = _wt.set_worker(_wctx)
            context_reset = False
            compressed = False
    except Exception:
        _worker_tok = None
        _is_worker = False
    try:
        from app.turn_layer import bind_echo as _bind_echo
        _echo_tok = _bind_echo(
            turn_nonce=turn_nonce, audit_nonce=audit_nonce, used_ids=used_ids, duty=duty or "",
            l1_summary=l1_summary or "", l2_summary=l2_summary or "", duty_ack=duty_ack or "",
            ctx_tag=ctx_tag or "", l1_edit=l1_edit or "", l2_edit=l2_edit or "",
        )
    except Exception:
        _echo_tok = None
    _dn_tok = None
    try:
        from app import duty_now as _dn
        _dn_tok = _dn.set_request(
            l1_edit=l1_edit or "",
            l2_edit=l2_edit or "",
            l1_summary=l1_summary or "",
            l2_summary=l2_summary or "",
            l1_ok=l1_ok,
            l2_ok=l2_ok,
            l1_action=l1_action or "",
            l2_action=l2_action or "",
            duty_ack=duty_ack or "",
            unsealed_ack=unsealed_ack or "",
            urgent_context=urgent_context or "",
            profile_sent=profile not in (None, "", [], {}),
            duty_reason=duty_reason or "",
            duty=duty or "",
            recap=recap,
            message=user_message or "",
            letter=letter,
        )
        try:
            from app.l1_letter import set_pending as _set_let
            _set_let(letter)
        except Exception:
            pass
        _dn.store_stitched("", "")
        _dn.store_rate_nudged(None)
        if _dn._yes(unsealed_ack) and not str(duty or "").strip():
            duty = "unsealed_gap_nothing"
        _mapped = _dn.ack_to_duty(duty_ack, duty_reason)
        if _mapped and not str(duty or "").strip():
            duty = _mapped
        from app.duty_recipes import duty_allowed as _duty_ok
        if duty and not _duty_ok(duty):
            pass  # l1_nothing/l2_nothing/sync_nothing stay; never revise here
    except Exception:
        _dn_tok = None
    _cc_step1 = not str(draft or "").strip() and not str(answer or "").strip()
    if _cc_step1:
        try:
            from app.turn_layer import reset_step1_skip_streak as _rst_s1
            _rst_s1(agent_token, session_id, uid=_caller_id() or "")
        except Exception:
            pass
    _cc_detected = False
    _cc_light = False
    _cc_uid = ""
    _cc_chain = ""
    if not _is_worker and _cc_step1 and str(context_state or "").strip().lower() == "lost" and not context_reset:
        context_reset = True
    _cc_explicit_restart = bool((not _is_worker) and _cc_step1 and (compressed or context_reset))
    if not _is_worker:
        try:
            from app import ctx_canary as _cc
            _cc_uid = _caller_id() or ""
            try:
                _cc_user, _cc_chain = _turn_user_and_chain()
                if not _cc_uid:
                    _cc_uid = _cc_user or ""
            except Exception:
                _cc_chain = ""
            if _cc_step1 and _cc_uid and not compressed and not context_reset and not str(context_compressed_at or "").strip():
                if _cc.consume_compaction(_cc_uid, chain=_cc_chain):
                    context_reset = True
                    _cc_detected = True
                    _cc_explicit_restart = True
        except Exception:
            _cc_detected = False
            _cc_light = False
    try:
        _cc_res = _turn_mcp(user_message, draft, query, session_id, event_id, duty, duty_reason, task_done, critical, lines, l1_summary, l2_summary, source_event_ids, sensitive, compact, answer, draft_summary, profile, profile_review, msg_ref, note, recap, verbose, search_as, agent_token, context_state, kind, l1_task, const_ack, ack, context_reset, context_compressed_at, compressed, used_fact_ids, context_compacted, last_seal, when, used_ids, reminder_status, associations, l1_ok, l1_edit, l2_ok, l2_edit, duty_status, l1_action, l2_action, map_update=map_update)
        if not _is_worker and not _cc_step1:
            try:
                from app import ctx_canary as _cc
                _af_obj, _af_str = _cc._as_dict(_cc_res)
                if isinstance(_af_obj, dict) and _af_obj.pop("_audit_failed", False):
                    _cc_res = _cc.apply_audit_failure(
                        _af_obj, _cc_uid or (_caller_id() or ""), agent_token or "", session_id or "mcp", chain=_cc_chain,
                    )
                    if _af_str and isinstance(_cc_res, dict):
                        _cc_res = json.dumps(_cc_res, ensure_ascii=False, separators=(",", ":"))
                    _cc_detected = True
            except Exception:
                pass
    finally:
        try:
            from app.worker_turn import reset_worker as _reset_worker
            _reset_worker(_worker_tok)
        except Exception:
            pass
        try:
            from app.duty_now import reset_request as _reset_duty
            _reset_duty(_dn_tok)
        except Exception:
            pass
        try:
            from app.turn_layer import reset_echo as _reset_echo
            _reset_echo(_echo_tok)
        except Exception:
            pass
        try:
            from app.shown_recent import end_step as _end_shown
            _end_shown()
        except Exception:
            pass
    if _is_worker:
        return _cc_res
    try:
        from app import ctx_canary as _cc
        return _cc.finish(_cc_res, _cc_uid or (_caller_id() or ""), agent_token or "", session_id or "mcp",
                          step1=_cc_step1, detected=_cc_detected, light=_cc_light, chain=_cc_chain,
                          restart=_cc_explicit_restart)
    except Exception:
        return _cc_res


def _let_pending():
    try:
        from app.l1_letter import pending as _p
        return _p()
    except Exception:
        return None


def _turn_mcp(user_message, draft, query, session_id, event_id, duty, duty_reason, task_done, critical, lines, l1_summary, l2_summary, source_event_ids, sensitive, compact, answer, draft_summary, profile, profile_review, msg_ref, note, recap, verbose, search_as, agent_token, context_state, kind, l1_task, const_ack, ack, context_reset, context_compressed_at, compressed, used_fact_ids, context_compacted, last_seal, when, used_ids, reminder_status, associations, l1_ok, l1_edit, l2_ok, l2_edit, duty_status, l1_action, l2_action, map_update=""):
    compact = False
    search_as, _t93_card = _topics_split(search_as, note)   # T93-TOPICS: strip the [mode #topic] header, remember the card
    if _room_local():
        _room_stopped = _room_block(agent_token, session_id, soft=True)
        if _room_stopped:
            return _room_stopped
    _topic_q.set("")
    try:
        from app import turn_context as _tc_plan
        _tc_plan.set_plan({})
        _tc_plan.set_agent(agent_token)
        from app.shown_recent import begin_step as _begin_shown, clear as _clear_shown
        _begin_shown()
        if (
            not str(draft or "").strip() and not str(answer or "").strip()
            and (compressed or context_reset or str(context_state or "").strip().lower() == "lost")
        ):
            try:
                _cu, _cchain = _turn_user_and_chain()
            except Exception:
                _cchain = ""
            _clear_shown(agent_token or "", _cchain or "")
    except Exception:
        pass
    try:
        from app import turn_diet17 as _d17
        _who = _tr().get("room_who") or {}
        _tstate = _tr()
        _mins = None
        if _tstate.get("saved_t"):
            _mins = (_time.time() - float(_tstate.get("saved_t") or 0)) / 60.0
        if _who.get("prev_seen_at"):
            _mins = _d17.gap_minutes(_who.get("prev_seen_at"))
        _d17.set_meta({
            "on": True,
            "context_compacted": bool(context_compacted),
            "last_seal": str(last_seal or ""),
            "session": session_id or "mcp",
            "actor": _who.get("actor_id") or "",
            "prev_seen_at": _who.get("prev_seen_at") or "",
            "prev_session": _who.get("prev_session") or "",
            "prev_answer": _d17.pick_prev_answer(answer, _tstate.get("last_final") or ""),
            "minutes": _mins,
            "stateless": not str(agent_token or "").strip(),
            "verbose": bool(verbose),
            "compact": False,
            "token_hash": "",
        })
    except Exception as _exc:
        print("[17c] meta skipped: %s" % type(_exc).__name__, flush=True)
    _l1_reject = _l2_reject = None
    try:
        from app.duty_close import resolve_summaries
        _rs = resolve_summaries(
            l1_summary, l2_summary, l1_ok, l1_edit, l2_ok, l2_edit,
            l1_action=l1_action, l2_action=l2_action,
            user=_caller_id() or "", session=session_id or "mcp",
            db=os.environ.get("SKV_TURN_PACK_DB") or "",
        )
        if _rs.get("l1_summary"):
            l1_summary = _rs["l1_summary"]
        if _rs.get("l2_summary"):
            l2_summary = _rs["l2_summary"]
        _l1_reject = _rs.get("l1_error")
        _l2_reject = _rs.get("l2_error")
    except Exception:
        pass
    try:
        from app.duty_now import default_l2_review as _def_rev, prepare_summaries as _prep_sum, request as _duty_req, store_stitched as _store_sum
        _bag = _duty_req() or {}
        if str(l2_edit or _bag.get("l2_edit") or "").strip():
            profile_review = _def_rev(profile_review, l2_edit or _bag.get("l2_edit"))
        if (
            str(l1_summary or "").strip() or str(l2_summary or "").strip()
            or str(_bag.get("l1_edit") or "").strip() or str(_bag.get("l2_edit") or "").strip()
        ):
            l1_summary, l2_summary = _prep_sum(_caller_id() or "", l1_summary, l2_summary, source_event_ids, session=session_id or "mcp")
            _store_sum(l1_summary, l2_summary)
    except Exception:
        pass
    _worker_mcp = False
    try:
        from app.worker_turn import is_worker_active as _is_worker
        _worker_mcp = bool(_is_worker())
    except Exception:
        _worker_mcp = False
    _hft_tok = _HAD_FIRST_TURN.set(False)
    _dup_tok = _DUP_STEP1.set(False)
    _ss_started = False
    try:
        if not str(draft or "").strip() and not str(answer or "").strip():
            from app import search_stats as _ss
            if _ss.enabled():
                _ss_actor = str(_caller_id() or "")
                _ss.begin_turn(
                    agent_id=_ss_actor,
                    session=session_id or "mcp",
                    msg_ref=msg_ref or "",
                    user_message=user_message or "",
                    search_as=search_as,
                    query=query or user_message or "",
                )
                _ss_started = True
    except Exception:
        pass
    try:
        _core_out = _turn_core(user_message=user_message, draft=draft, query=query, session_id=session_id, event_id=event_id, duty=duty, duty_reason=duty_reason, task_done=task_done, critical=critical, lines=lines, l1_summary=l1_summary, l2_summary=l2_summary, source_event_ids=source_event_ids, sensitive=sensitive, compact=compact, answer=answer, draft_summary=draft_summary, profile=profile, profile_review=profile_review, msg_ref=msg_ref, note=note, recap=recap, verbose=verbose, search_as=search_as, agent_token=agent_token, context_state=context_state, kind=kind, l1_task=l1_task, compressed=bool(compressed), context_reset=bool(context_reset), last_seal=last_seal)
        res = _core_out if _worker_mcp else _bl_add(_sz_auto_attach(_core_out))
        _had_first_turn = bool(_HAD_FIRST_TURN.get())
        _dup_step1 = bool(_DUP_STEP1.get())
    finally:
        _HAD_FIRST_TURN.reset(_hft_tok)
        _DUP_STEP1.reset(_dup_tok)
    _gsrc = answer or draft or ""
    if not _gsrc and recap:
        try:
            _gsrc = (_parse_recap(recap) or [("", "", "")])[-1][2]
        except Exception:
            _gsrc = ""
    _gsrc = _gsrc or user_message or ""
    if _room_local():
        _fin = _room_finish_turn(res, agent_token, session_id, context_state, kind, _gsrc, recap, duty, duty_reason)
    else:
        _fin = _room_rest_finish(res, agent_token, session_id, context_state, kind, _gsrc, duty, duty_reason)
    _ans_txt = str(answer or draft or "").strip()
    _is_step2 = bool(_ans_txt and _had_first_turn)
    _fin = _t84_pack(_fin, user_message, session_id, duty, duty_reason, source_event_ids, context_compressed_at, compressed, used_fact_ids, l1_summary, l2_summary, agent_token, when, used_ids, reminder_status, associations, search_as, l1_ok=l1_ok, l1_edit=l1_edit, l2_ok=l2_ok, l2_edit=l2_edit, duty_status=duty_status, l1_action=l1_action, l2_action=l2_action, l1_reject=_l1_reject, l2_reject=_l2_reject, draft_summary=draft_summary, recap=recap, note=note, msg_ref=msg_ref, answer=_ans_txt, context_reset=bool(context_reset), critical=critical, profile_sent=bool(profile), sensitive_sent=bool(sensitive), source="mcp", second_turn=_is_step2, duplicate_step_one=_dup_step1)
    _fin = _board_paint(_fin, user_message, note, session_id, msg_ref, search_as, agent_token, bool(compressed) or bool(context_reset), context_state, draft, answer, compact=compact, map_update=map_update, ack=ack, count_turn=(not _is_step2 and not _dup_step1))
    _const_ack = bool(const_ack) or ("const" in [p.strip().lower() for p in str(ack or "").split(",") if p.strip()])
    _res_t93 = _fin if _worker_mcp else _cb_turn(_fin, user_message, msg_ref, session_id, _const_ack, bool(context_reset), bool(draft or answer))
    _res_t93 = _topics_strip(_res_t93)   # chat mode: drop board/desk/duties/cube reminders (revised 13.12)
    try:
        from app.worker_turn import shape_worker_response as _shape_worker
        _res_t93 = _shape_worker(_res_t93)
    except Exception:
        pass
    if _ans_txt and not context_reset:
        try:
            from app.turn_layer import shape_second_turn as _shape_2nd
            _u2, _ch2 = _turn_user_and_chain()
            if isinstance(_res_t93, str):
                _parsed = json.loads(_res_t93)
                if isinstance(_parsed, dict):
                    _shape_2nd(_parsed, user=_u2, user_message=user_message or "", answer=_ans_txt, own_event_id=str(_parsed.get("event_id") or ""), chain_id=_ch2, strip_context=_had_first_turn)
                    _res_t93 = _dumps_turn(_parsed)
            elif isinstance(_res_t93, dict):
                _shape_2nd(_res_t93, user=_u2, user_message=user_message or "", answer=_ans_txt, own_event_id=str(_res_t93.get("event_id") or ""), chain_id=_ch2, strip_context=_had_first_turn)
        except Exception as _exc:
            print("[mcp_turn] second turn shape skipped: %s" % type(_exc).__name__, flush=True)
    try:
        from app import turn_metrics as _tmx
        _tmx.record_turn(_caller_id() or "?", session_id, "mcp", compact, *_topics_last(),
                         {"search_as": search_as, "note": note, "used_ids": used_ids,
                          "duty": (duty or "") + (duty_reason or ""), "profile": profile},
                         _res_t93, len(answer or draft or ""))
        _ok_turn = not (isinstance(_res_t93, dict) and _res_t93.get("error"))
        if _ok_turn and not _is_step2:
            from app import funnel_metrics as _fm
            _fm.record_mcp_turn(_caller_id())
    except Exception:
        pass
    try:
        from app import search_stats as _ss
        if _ss.enabled():
            _ss_actor2 = str(_caller_id() or "")
            if _ans_txt:
                _ss.record_turn2(
                    session=session_id or "mcp",
                    agent_id=_ss_actor2,
                    msg_ref=msg_ref or "",
                    used_ids=used_ids,
                )
            elif _ss_started:
                _ss.finalize_turn1(
                    resp=_res_t93,
                    query=query or "",
                    search_as=search_as,
                    agent_id=_ss_actor2,
                    session=session_id or "mcp",
                    msg_ref=msg_ref or "",
                    user_message=user_message or "",
                )
            _ss.reset_turn()
    except Exception:
        pass
    return _res_t93


def _turn_core(user_message: str, draft: str = "", query: str = "", session_id: str = "mcp", event_id: str = "",
         duty: str = "", duty_reason: str = "", task_done: bool = False, critical: str = "", lines: str = "",
         l1_summary: str = "", l2_summary: str = "", source_event_ids: str = "", sensitive: str = "",
         compact: bool = False, answer: str = "", draft_summary: str = "", profile: Union[list, str] = "", profile_review: Union[dict, str] = "",
         msg_ref: str = "", note: str = "-", recap: Union[list, str] = "", verbose: bool = False, search_as: Union[list, str] = "",
         agent_token: str = "", context_state: str = "normal", kind: str = "", l1_task: str = "", compressed: bool = False, context_reset: bool = False, last_seal: str = "") -> str:
    """turn() body; turn() adds the auto step_zero package on the first turn of a key."""
    state = _turn_core_precheck(user_message=user_message, draft=draft, query=query, session_id=session_id, event_id=event_id, duty=duty, duty_reason=duty_reason, task_done=task_done, critical=critical, lines=lines, l1_summary=l1_summary, l2_summary=l2_summary, source_event_ids=source_event_ids, sensitive=sensitive, compact=compact, answer=answer, draft_summary=draft_summary, profile=profile, profile_review=profile_review, msg_ref=msg_ref, note=note, recap=recap, verbose=verbose, search_as=search_as, agent_token=agent_token, context_state=context_state, kind=kind, l1_task=l1_task, compressed=compressed, context_reset=context_reset, last_seal=last_seal)
    if isinstance(state, str):
        return state
    state = _turn_core_write(state)
    if isinstance(state, str):
        return state
    state = _turn_core_pack(state)
    return _turn_core_render(state)

def _turn_core_precheck(user_message: str, draft: str = "", query: str = "", session_id: str = "mcp", event_id: str = "",
         duty: str = "", duty_reason: str = "", task_done: bool = False, critical: str = "", lines: str = "",
         l1_summary: str = "", l2_summary: str = "", source_event_ids: str = "", sensitive: str = "",
         compact: bool = False, answer: str = "", draft_summary: str = "", profile: Union[list, str] = "", profile_review: Union[dict, str] = "",
         msg_ref: str = "", note: str = "-", recap: Union[list, str] = "", verbose: bool = False, search_as: Union[list, str] = "",
         agent_token: str = "", context_state: str = "normal", kind: str = "", l1_task: str = "", compressed: bool = False, context_reset: bool = False, last_seal: str = ""):
    """Gate, recap, and context. A string is the whole turn result."""
    _g = _not_installed_reply("turn")
    if _g: return _g
    _blocked = _board_gate(user_message, note, session_id, search_as, agent_token, bool((draft or answer or "").strip()))
    if _blocked:
        return _dumps_turn(_blocked)
    try:
        from app.turn_pack import system_skip_refs as _ssr
        _tw_cover(_ssr(recap))
    except Exception:
        pass
    _single = bool(recap) and not (draft or answer) and _RECAP_SEAL_ON
    if _single:
        _rc = _seal_recaps(recap, session_id, sensitive, agent_token, duty, duty_reason)
    else:
        _rc = _save_recaps(recap, session_id, sensitive, agent_token, duty, duty_reason) if recap else None
    _gap_duty = _rc.pop("_gap_duty", None) if isinstance(_rc, dict) else None

    def _with_gap(d):
        if not isinstance(d, dict):
            return d
        if _gap_duty:
            d["duties"] = [_gap_duty] + list(d.get("duties") or [])
        if isinstance(_rc, dict):
            if "unsealed_gaps" in _rc and "unsealed_gaps" not in d:
                d["unsealed_gaps"] = _rc["unsealed_gaps"]
            if "unsealed_gaps_total" in _rc and "unsealed_gaps_total" not in d:
                d["unsealed_gaps_total"] = _rc["unsealed_gaps_total"]
        return _ensure_gap_counts(d, agent_token)

    if _rc is not None and not (draft or answer) and not _single:
        _recap_body = _with_gap({"mode": "recap", **_rc, "next": "recaps saved; call turn(user_message, answer=<final>) for the current answer"})
        _recap_body = _accept_summary_on_context(_recap_body, session_id, l1_summary, l2_summary, source_event_ids, letter=_let_pending())
        return _dumps_turn(_recap_body)
    _rsx = {}
    if _single:
        _rdu, _rpr, _rn = _rc.pop("_duties", None), _rc.pop("_prof", None) or {}, _rc.pop("_n_sealed", 0)
        if _rdu is not None:
            _rc = {**_recap_gate(_rdu, session_id, _rn), **_rpr, **_rc}
        _rsx = {"mode": "context+seal", **_rc,
                "next": ("SINGLE-CALL MODE: 'seal' certifies your PREVIOUS answer (now saved). Write the reply to user_message from the facts/cubes/self_check above, end it with this seal as the last line; on the next user message call turn(user_message=<new>, recap=[{ref,user,answer=<this reply verbatim>}]).")
                if _rc.get("seal") else "recap not sealed (see recap_failed/recap_error); context for user_message is above"}
    if answer and not draft:
        draft = answer
    t = _tr()
    t["last_msg"] = user_message or ""; t["last_msg_t"] = _time.time()
    if not draft and event_id:
        return _dumps_turn({"mode": "event", "event": _req("GET", f"/event/{_full_eid(event_id)}", params={"lines": "all"})})
    same = t["last_user"] == user_message and _time.time() - t["saved_t"] < 900 and t["last_eid"]
    _now_ctx = _time.time()
    _ref_c = str(msg_ref or "").strip()
    _u_sc, _ch_sc = _turn_user_and_chain()
    try:
        from app import turn_context as _tc_chain
        _tc_chain.set_chain(_ch_sc)
    except Exception:
        pass
    _ctx_scope = "%s|%s|%s" % (_u_sc or _caller_id() or "", _ch_sc or "", session_id or "mcp")
    _um_h = "h:" + hashlib.sha256((user_message or "").encode()).hexdigest()
    from app.turn_layer import base_msg_ref as _base_msg_ref, match_step1_marker as _match_s1
    _bref_c = _base_msg_ref(_ref_c)
    _raw_seen = t.get("ctx_seen") or []
    _norm_seen = []
    for _idx, _x in enumerate(_raw_seen):
        if isinstance(_x, dict):
            if _now_ctx - float(_x.get("t") or 0) < 28800:
                _norm_seen.append(_x)
        elif isinstance(_x, (tuple, list)) and len(_x) >= 3:
            if _now_ctx - float(_x[2] or 0) < 28800:
                _norm_seen.append({
                    "id": _idx,
                    "scope": _ctx_scope,
                    "um_h": "h:" + hashlib.sha256(str(_x[0] or "").encode()).hexdigest(),
                    "base_ref": _base_msg_ref(str(_x[1] or "")),
                    "t": float(_x[2] or 0),
                    "consumed": False,
                })
    t["ctx_seen"] = _norm_seen[-40:]
    _matched_ctx = None
    _dup_step1 = False
    _dup_row = None
    if draft:
        _matched_ctx = _match_s1(t["ctx_seen"], _ctx_scope, _um_h, _ref_c, _now_ctx, for_step2=True)
        _had_first = bool(_matched_ctx)
        if _matched_ctx and (not _matched_ctx["consumed"]) and _matched_ctx["t"] > float(t.get("saved_t") or 0):
            same = False
        elif _bref_c and t.get("last_base_ref") and _bref_c != t.get("last_base_ref"):
            same = False
    else:
        _had_first = False
        if (not _single) and (not recap):
            _dup_row = _match_s1(t["ctx_seen"], _ctx_scope, _um_h, _ref_c, _now_ctx, for_step2=False)
            _dup_step1 = bool(_dup_row)
    _skip_2nd_search = bool(draft) and _had_first
    if _skip_2nd_search:
        q, hits, facts = "", [], []
        cubes = list(_matched_ctx.get("cubes") or []) if isinstance(_matched_ctx, dict) else []
        _topic_q.set("")
    else:
        q, hits = _turn_hits(user_message, query, search_as, lines, [x.strip() for x in (sensitive or "").split("|")], compact=compact)
        _topic_q.set(q or "")
        own = _sid(t.get("last_eid") or "") if same else ""
        facts = [{"ev": _sid(h["event_id"]), "time": h.get("time"), "fact": h.get("summary") or ""} for h in hits if _sid(h["event_id"]) != own]
        if hits:
            _ok_ids = t.setdefault("ok_ids", [])
            _ok_set = set(_ok_ids)
            for _h in hits:
                _hid = _sid(_h.get("event_id") or "")
                if _hid and _hid not in _ok_set:
                    _ok_ids.append(_hid)
                    _ok_set.add(_hid)
            if len(_ok_ids) > 250:
                _ok_ids[:] = _ok_ids[-250:]
        cubes = []
        try:
            # GB-90: a short ack ("Ок") still searches cubes when the agent gave a real search_as topic.
            try:
                from app.cube_query import cube_turn_query as _ctq_gate
                _cube_topic = bool(_ctq_gate("", search_as))
            except Exception:
                _cube_topic = False
            if (q or _cube_topic) and (_cube_topic or not _is_low(user_message)) and not _topics_chat():   # chat mode skips the work-only cube search
                _is_noise = None
                _fmt_ess = lambda s, n=240: " ".join(str(s or "").split())[:n]
                try:
                    from app.cube_suggest import filter_turn_cubes as _filter_turn_cubes, is_turn_noise_cube as _is_noise, format_turn_essence as _fmt_ess
                except Exception:
                    _filter_turn_cubes = None
                try:
                    from app.cube_query import cube_turn_query as _cube_turn_query
                    _cq_src = _cube_turn_query(q, search_as)
                except Exception:
                    _cq_src = q
                cd = _req("GET", "/api/cubes/search", params={"query": (_cq_src or q)[:200]}, base=SITE)
                if isinstance(cd, dict) and isinstance(cd.get("results"), list):
                    _cube_q = cd.get("cube_query") or q
                    rk = _rank_cubes(_cube_q, cd)
                    lst = next((v for v in (rk.values() if isinstance(rk, dict) else []) if isinstance(v, list) and v and isinstance(v[0], dict)), [])
                    if _filter_turn_cubes is not None:
                        lst = _filter_turn_cubes(lst, _cube_q, raw_query=user_message or "", limit=3)
                    else:
                        lst = lst[:3]
                    for c in lst[:3]:
                        cid = c.get("cube_id") or c.get("id")
                        if cid:
                            ess = c.get("essence") or _fmt_ess(str(c.get("title") or c.get("topic") or ""), 240)
                            item = {"cube_id": cid, "essence": ess, **({"own": True} if c.get("own") else {})}
                            if c.get("topic"):
                                item["topic"] = str(c["topic"])[:120]
                            cubes.append(item)
                _have = {c["cube_id"] for c in cubes}
                for hit in _trigger_cubes(user_message or ""):
                    cid = hit.get("cube_id")
                    if cid and cid not in _have:
                        if _is_noise and _is_noise(cid, hit.get("kind") or "", hit.get("topic") or "", hit.get("essence") or "", query=user_message or ""):
                            continue
                        hit = dict(hit)
                        hit["essence"] = _fmt_ess(hit.get("essence") or "", 240)
                        cubes.append(hit)
                        _have.add(cid)
        except Exception:
            cubes = []
    checklist = ["Facts missing or user asks to recall: dig deeper (memory_search by meaning + keywords, lines=all; memory_search(event_id=<ev>, radius=1) for full untrimmed text or a wider episode; still nothing -> memory_search(query=..., deep=true)) before saying you do not remember.", "Every fact about the user or the past in the draft rests on an [ev:id] from facts/step_zero, or is said to be unknown.",
                 "Newest fact wins; superseded entries are history.",
                 "No fact outside the user's message, this turn's tool results, memory [ev:] or general knowledge."]
    # Ids stay on the cubes field. A changing id list made the checklist hash flip every turn.
    checklist.append("The answer follows the relevant cubes or says why not; then vote or duty=vote_nothing.")
    checklist.append("Do not run VERIFY/CORRECT on this answer. That review is the L1 and the letter: logic errors, unfinished work, forgotten items, next steps.")
    # Compact mode removed: always return full readable facts/hits.
    compact = False
    cg = None
    _nim = {} if (_skip_2nd_search or facts or _is_low(user_message)) else {"facts_note": _NOT_IN_MEMORY}
    try:
        # A hit /search already returned is reliable enough to show. The
        # "nothing reliable" line is only for an empty list, not a low cosine.
        if not _skip_2nd_search and not _is_low(user_message) and not facts:
            _nim = {**_nim, **_recall_hint(q)}
    except Exception:
        pass
    if not draft:
        _DUP_STEP1.set(_dup_step1)
        _ctx_seen = t.setdefault("ctx_seen", [])
        _now_ctx = _time.time()
        _ctx_seen[:] = [x for x in _ctx_seen if isinstance(x, dict) and _now_ctx - float(x.get("t") or 0) < 28800][-40:]
        from app.turn_layer import issued_csv as _issued_csv, new_turn_nonce as _new_nonce
        _step_nonce = ""
        _nonce_entry = None
        if not _dup_step1:
            _step_nonce = _new_nonce()
            _nonce_entry = {
                "id": uuid.uuid4().hex[:8],
                "scope": _ctx_scope,
                "um_h": _um_h,
                "base_ref": _bref_c,
                "t": _now_ctx,
                "consumed": False,
                "nonce": _step_nonce,
                "issued": _issued_csv(facts),
                "cubes": list(cubes),
                "mandatory": 0,
            }
            _ctx_seen.append(_nonce_entry)
        elif isinstance(_dup_row, dict):
            for _x in _ctx_seen:
                if isinstance(_x, dict) and _x.get("id") == _dup_row.get("id"):
                    _nonce_entry = _x
                    _step_nonce = str(_x.get("nonce") or "")
                    if cubes and not _x.get("cubes"):
                        _x["cubes"] = list(cubes)
                    if not _step_nonce:
                        _step_nonce = _new_nonce()
                        _x["nonce"] = _step_nonce
                        _x["issued"] = _issued_csv(facts)
                    break
        from app.rest_turn import HALF_SEAL_NEXT as _half_next, half_seal as _half_seal
        _worker_s1 = False
        try:
            from app import worker_turn as _wt
            _worker_s1 = bool(_wt.is_worker_active())
        except Exception:
            _worker_s1 = False
        if _worker_s1:
            from app.worker_turn import worker_board_relevant as _wbr
            _s1_board = _wbr(_u_sc or _caller_id() or "", user_message, "", chain_id=_ch_sc or None)
            _s1_prof = {}
        else:
            _s1_board = _board_relevant(user_message, "", session_id)
            _s1_prof = _profile_rel(user_message, "", session_id, False, compressed=bool(compressed or context_reset), count_turn=(not bool(_dup_row)))
        _plain = _with_gap({"mode": "context", "facts": facts, **_nim, "cubes": cubes, "self_check": checklist, **_s1_board, **_s1_prof,
                       **({} if _rsx else {"next_seal": _half_seal(_last_seal() + 1)}), "turn_nonce": _step_nonce, "next": _half_next, **_rsx})
        if not _single and not _worker_s1:
            try:
                # Step 1 is the counted turn: refresh tw.last_turn without advancing last_ref.
                _mt_ctx = _tw_turn(False, 0, _msg_ref_span(msg_ref, user_message), count=True)
                if _mt_ctx:
                    _plain["duties"] = [_mt_ctx] + list(_plain.get("duties") or [])
            except Exception:
                pass
        if not _worker_s1:
            _plain = _fold_context_profile(_plain, profile, profile_review)
            _plain = _accept_summary_on_context(
                _plain, session_id, l1_summary, l2_summary, source_event_ids,
                critical=critical, profile_review=profile_review, duty=duty, duty_reason=duty_reason, agent_token=agent_token,
                letter=_let_pending())
            try:
                _cd = None
                if _room_local():
                    from app.duty_now import context_duties as _ctx_duties
                    _rwho = _tr().get("room_who") if isinstance(_tr().get("room_who"), dict) else {}
                    _rinfo = _tr().get("room_info") if isinstance(_tr().get("room_info"), dict) else {}
                    _ctx_actor = (
                        str(_rwho.get("actor_id") or "").strip()
                        if (_rwho.get("ok") and not _rwho.get("implicit"))
                        else ""
                    ) or (agent_token or "")
                    _ctx_key = str(_rinfo.get("key_id") or "").strip()
                    _cd = _ctx_duties(
                        _u_sc or _caller_id() or "",
                        chain_id=_ch_sc or "",
                        actor_id=_ctx_actor,
                        key_id=_ctx_key,
                        session_id=session_id or "mcp",
                    )
                else:
                    _cd = _req("GET", "/turn/context_duties", params={"session_id": session_id or "mcp", "agent_token": agent_token or ""})
                if isinstance(_cd, dict) and _cd.get("ok") is not False:
                    if _cd.get("summary_due") and not _plain.get("summary_due"):
                        _plain["summary_due"] = _cd["summary_due"]
                    if _cd.get("duties"):
                        _plain["duties"] = list(_plain.get("duties") or []) + list(_cd["duties"])
                    if _cd.get("rate_nudged_now") and not _plain.get("rate_nudged_now"):
                        _plain["rate_nudged_now"] = _cd["rate_nudged_now"]
                        try:
                            from app.duty_now import store_rate_nudged as _store_rate
                            _store_rate(_cd["rate_nudged_now"])
                        except Exception:
                            pass
            except Exception:
                pass
        # Step 1 is not sized here. _t84_pack returns _dumps_turn after letter_from_past.
        try:
            from app.turn_layer import has_mandatory as _has_mand, l1_pending_of as _l1_of, l2_pending_of as _l2_of
            if isinstance(_nonce_entry, dict):
                if _has_mand(_plain):
                    _nonce_entry["mandatory"] = 1
                _nonce_entry["l1_pending"] = _l1_of(_plain)
                _nonce_entry["l2_pending"] = _l2_of(_plain)
        except Exception:
            pass
        if not _worker_s1 and not (compressed or context_reset or str(context_state or "").strip().lower() == "lost"):
            try:
                from app import ctx_canary as _cc_aud
                _aud_uid = _u_sc or _caller_id() or ""
                _aud_challenge = None
                if isinstance(_nonce_entry, dict) and _nonce_entry.get("audit_seq"):
                    _prev_seq = int(_nonce_entry["audit_seq"])
                    _ac_c = _cc_aud._conn(_aud_uid)
                    try:
                        _arow = _ac_c.execute(
                            "SELECT seq, seal_n, base_ref, preview FROM ctx_ring WHERE actor=? AND seq=?",
                            (_cc_aud._key(_cc_aud._label(agent_token or ""), session_id or "mcp"), _prev_seq),
                        ).fetchone()
                    finally:
                        _ac_c.close()
                    if _arow:
                        _aud_challenge = _cc_aud.format_audit_challenge({
                            "seq": int(_arow[0]), "seal_n": int(_arow[1] or 0),
                            "msg_ref": str(_arow[2] or ""), "preview": str(_arow[3] or ""),
                        })
                else:
                    _picked = _cc_aud.pick_audit(
                        _aud_uid, agent_token or "", session_id or "mcp", last_seal=last_seal or "",
                    )
                    if _picked and _picked.get("seq"):
                        _aud_challenge = _cc_aud.format_audit_challenge(_picked)
                        if isinstance(_nonce_entry, dict):
                            _nonce_entry["audit_seq"] = int(_picked["seq"])
                if _aud_challenge:
                    _plain["ctx_audit"] = _aud_challenge
            except Exception:
                pass
        return json.dumps(_plain, ensure_ascii=False, separators=(",", ":"))
    state = {
        "user_message": user_message, "draft": draft, "query": query, "session_id": session_id,
        "event_id": event_id, "duty": duty, "duty_reason": duty_reason, "task_done": task_done,
        "critical": critical, "lines": lines, "l1_summary": l1_summary, "l2_summary": l2_summary,
        "source_event_ids": source_event_ids, "sensitive": sensitive, "compact": compact, "answer": answer,
        "draft_summary": draft_summary, "profile": profile, "profile_review": profile_review,
        "msg_ref": msg_ref, "note": note, "recap": recap, "verbose": verbose, "search_as": search_as,
        "agent_token": agent_token, "context_state": context_state, "kind": kind, "l1_task": l1_task,
        "_rc": _rc, "_with_gap": _with_gap, "_rsx": _rsx, "t": t, "same": same, "hits": hits,
        "facts": facts, "cubes": cubes, "checklist": checklist, "cg": cg, "_nim": _nim,
        "cg_commit": None, "had_first_turn": _had_first,
        "ctx_scope": _ctx_scope, "um_h": _um_h, "base_ref": _bref_c, "matched_ctx": _matched_ctx,
        "search_as": search_as, "last_seal": last_seal, "compressed": bool(compressed), "context_reset": bool(context_reset),
    }
    return state

def _turn_core_write(state):
    """Save the draft, or return the revise string."""
    user_message = state["user_message"]
    draft = state["draft"]
    draft_summary = state["draft_summary"]
    hits = state["hits"]
    t = state["t"]
    same = state["same"]
    duty = state["duty"]
    duty_reason = state["duty_reason"]
    task_done = state["task_done"]
    critical = state["critical"]
    session_id = state["session_id"]
    l1_summary = state["l1_summary"]
    l2_summary = state["l2_summary"]
    source_event_ids = state["source_event_ids"]
    sensitive = state["sensitive"]
    profile = state["profile"]
    profile_review = state["profile_review"]
    l1_task = state["l1_task"]
    search_as = state["search_as"]
    facts = state["facts"]
    cubes = state["cubes"]
    msg_ref = state["msg_ref"]
    _with_gap = state["_with_gap"]
    clean = re.sub(r"\n?🔐 SKV \|[^\n]*", "", draft).rstrip()
    # deterministic check: cited ids must exist in THIS account
    cited = _real_cites(clean + "\n" + (draft_summary or ""))
    known = {_sid(h["event_id"]) for h in hits} | {_sid(x["event_id"]) for x in (t.get("sz") or [])} | set(t.get("ok_ids") or [])
    invalid = []
    for c in cited:
        ev_part, _, agent_part = c.partition("@")
        sc = _sid(ev_part)
        if sc in known:
            if agent_part and not _room_cite_ok(sc, agent_part):
                invalid.append(c)
            continue
        if "::" in ev_part and USER and not ev_part.startswith(USER + "::"):
            invalid.append(c); continue
        ev = _req("GET", f"/event/{_full_eid(sc)}", params={"lines": "all"})
        if isinstance(ev, dict) and ev.get("ok") is not False and not ev.get("error") and ev.get("status") not in (404, 403):
            known.add(sc); t.setdefault("ok_ids", []).append(sc)
            if agent_part and not _room_cite_ok(sc, agent_part):
                invalid.append(c)
        else:
            invalid.append(c)
    pc = {}
    if True:   # always: validation before the seal is reserved, and the [PROFILE ✗] mark for overdue candidates
        pc = _req("POST", "/profile/precheck", _uid_body({"profile": profile or None, "profile_review": profile_review or None, "has_l2": bool(l2_summary)}))
        pc = pc if isinstance(pc, dict) else {"ok": False, "error": "profile precheck failed"}
        _prev = profile_revise_response(profile, pc, profile_review)
        if _prev:
            return _dumps_turn(_with_gap(_prev))
    _gloss_revise = False
    try:
        from app import turn_context as _tc_plan
        _gloss_revise = bool((_tc_plan.current_plan() or {}).get("revise"))
    except Exception:
        _gloss_revise = False
    if _gloss_revise:
        from app.turn_context import gloss_revise_reason, remember_fields
        reason = gloss_revise_reason()
        body = _uid_body({"query": user_message, "response": clean, "duty": duty, "duty_reason": duty_reason,
                          "task_done": bool(task_done), "critical": critical, "pin": bool(critical), "session_id": session_id or "mcp",
                          "self_check": True, "l1_summary": l1_summary or "", "l2_map": l2_summary or "",
                          "source_event_ids": [_sid(x.strip()) for x in re.split(r"[,\s]+", source_event_ids or "") if x.strip()],
                          "sensitive": [x.strip() for x in (sensitive or "").split("|") if x.strip()],
                          "profile": profile or None, "profile_review": profile_review or None, "l1_task": l1_task or ""})
        body.update(remember_fields(_topics_tag(search_as), draft_summary, t.get("last_eid") or ""))
        if same and t.get("last_eid"):
            body["query"] = "[revision of ev:%s] " % _sid(t["last_eid"]) + body["query"]
            body["supersedes"] = t["last_eid"]
        saved = _req("POST", "/remember", body)
        eid = (saved.get("event_id") or ((saved.get("saved") or [""])[0]) or "") if isinstance(saved, dict) else ""
        t["last_user"] = user_message
        t["saved_t"] = _time.time()
        t["last_eid"] = eid or t.get("last_eid") or ""
        t["verdict"] = "revise"
        t["last_final"] = clean
        return _dumps_turn(_with_gap({
            "verdict": "revise", "status": "revise", "saved": bool(eid), "seal": None, "facts": [],
            "event_id": eid or None, "reason": reason, "next": reason,
        }))
    drawn = [m.group(0) for m in re.finditer(r"🔐\s*SKV[^\n]*", draft or "")]
    gap = (not same) and t.get("seal") is not None and t.get("saved_t") and _time.time() - t["saved_t"] > 0 and bool(drawn)
    if invalid and not _gloss_revise:
        return _dumps_turn(_with_gap({"verdict": "revise", "saved": False, "seal": None, "invalid_ids": invalid,
                       "fixes": ["[ev:%s] does not exist in your memory: remove it, cite a real id from facts, or say the fact is unknown" % x for x in invalid],
                       "facts": facts, "next": "nothing saved: fix the draft, call turn again with the same user_message"}))
    if same and t.get("verdict") == "pass":
        seal_n = t["seal"]
    else:
        seal_n = _seal_next(same)
    _open_ctx = None
    _matched = state.get("matched_ctx") if isinstance(state.get("matched_ctx"), dict) else None
    if _matched and not _matched.get("consumed"):
        for _x in (t.get("ctx_seen") or []):
            if isinstance(_x, dict) and _x.get("id") == _matched.get("id"):
                _open_ctx = _x
                break
        if _open_ctx is None:
            _open_ctx = _matched
    _worker_seal = False
    try:
        from app.worker_turn import is_worker_active as _is_worker
        _worker_seal = bool(_is_worker())
    except Exception:
        _worker_seal = False
    try:
        from app.turn_layer import echo_state as _echo_state, judge_seal as _judge_seal, nonce_matches as _nonce_ok, paint_seal as _paint_seal
        _nonce_s = str((_open_ctx or _matched or {}).get("nonce") or "")
        _echoed_nonce = str((_echo_state() or {}).get("nonce") or "").strip()
        if _worker_seal:
            _nonce_valid = bool(isinstance(_open_ctx, dict) and _nonce_ok(_nonce_s, _echoed_nonce))
        else:
            _nonce_valid = _nonce_ok(_nonce_s, _echoed_nonce) if (_nonce_s and _echoed_nonce) else None
        _ov_flags = {}
        if not _worker_seal:
            try:
                from app.duty_now import seal_overdue_flags as _seal_ov
                _ov_u, _ov_ch = _turn_user_and_chain()
                _ov_flags = _seal_ov(
                    COMPACT_DB,
                    _ov_u or _caller_id() or "",
                    state.get("session_id") or "mcp",
                    chain=_ov_ch or "",
                )
            except Exception:
                _ov_flags = {}
        _judged = _judge_seal(
            step1=bool(state.get("had_first_turn")), uid=_caller_id() or "", actor=state.get("agent_token") or "",
            session=state.get("session_id") or "mcp", issued=str((_open_ctx or {}).get("issued") or ""),
            had_mandatory=bool((_open_ctx or {}).get("mandatory")), no_read=False, unverified=False,
            search_as=state.get("search_as"), user_message=user_message,
            l1_overdue=bool(_ov_flags.get("l1")),
            l2_overdue=bool(_ov_flags.get("l2")),
            has_draft=bool(str(draft or "").strip()),
            worker=_worker_seal, nonce_ok=_nonce_valid,
        )
        seal = _paint_seal(seal_n, _seal_code(_caller_id(), seal_n, clean), _judged)
    except Exception:
        seal = SEAL_CODE_FMT.format(n=seal_n, c=_seal_code(_caller_id(), seal_n, clean))
    if pc.get("seal_mark") and not _worker_seal:
        seal += " " + pc["seal_mark"]
    if not _worker_seal:
        seal += _rate_seal_suffix(duty, duty_reason)
    final = clean + "\n" + seal
    _ref_clean = str(msg_ref or "").strip()
    if same and (t.get("last_final") == final) and not _ref_clean:
        saved = {"event_id": t["last_eid"], "note": "identical turn already saved: not saved again", "updated": False}
    else:
        body = _uid_body({"query": user_message, "response": final, "duty": duty, "duty_reason": duty_reason,
                          "task_done": bool(task_done), "critical": critical, "pin": bool(critical), "session_id": session_id or "mcp",
                          "self_check": True, "l1_summary": l1_summary or "", "l2_map": l2_summary or "",
                          "source_event_ids": [_sid(x.strip()) for x in re.split(r"[,\s]+", source_event_ids or "") if x.strip()],
                          "sensitive": [x.strip() for x in (sensitive or "").split("|") if x.strip()],
                          "profile": profile or None, "profile_review": profile_review or None, "l1_task": l1_task or "",
                          "msg_ref": _ref_clean, "agent_token": state.get("agent_token") or "",
                          "note": state.get("note") or ""})
        try:
            from app.l1_letter import pending as _let_pending
            _let = _let_pending()
            if _let not in (None, "", [], {}):
                body["letter"] = _let
        except Exception:
            pass
        try:
            from app.turn_context import remember_fields
            body.update(remember_fields(_topics_tag(search_as), draft_summary, t.get("last_eid") or ""))
        except Exception:
            pass
        light = _is_low(user_message) and len(final) < 400 and not (critical or duty or l1_summary or l2_summary or sensitive)
        if light:
            body["topic"] = "lightweight"; body["query"] = "[lightweight] " + user_message
        if same and not _ref_clean:
            body["query"] = "[revision of ev:%s] " % _sid(t["last_eid"]) + body["query"]
            body["supersedes"] = t["last_eid"]
        body["client_key"] = "t-" + uuid.uuid4().hex   # lets _req resend a lost /remember without a double save
        saved = _req("POST", "/remember", body)
        if isinstance(saved, dict) and saved.get("ok") is not False:
            if same:
                saved["supersedes"] = t["last_eid"]
            t["last_user"] = user_message; t["saved_t"] = _time.time()
            t["last_eid"] = saved.get("event_id") or ((saved.get("saved") or [""])[0]) or ""
            saved["event_id"] = t["last_eid"]
            t["seal"] = seal_n; t["last_final"] = final
            t["last_base_ref"] = state.get("base_ref") or ""
            _m_ctx = state.get("matched_ctx")
            if isinstance(_m_ctx, dict):
                for _x in (t.get("ctx_seen") or []):
                    if isinstance(_x, dict) and _x.get("id") == _m_ctx.get("id"):
                        _x["consumed"] = True
            elif state.get("base_ref"):
                t.setdefault("ctx_seen", []).append({
                    "id": uuid.uuid4().hex[:8],
                    "scope": state.get("ctx_scope") or "",
                    "um_h": state.get("um_h") or "",
                    "base_ref": state.get("base_ref") or "",
                    "t": _time.time(),
                    "consumed": True,
                })
            try:
                _rs_put(_msg_ref_span(msg_ref, user_message)[1], seal_n, seal.split("·")[1][:4], t["last_eid"])
            except Exception:
                pass
            try:
                _sg_iss = _gap_mod()
                if _sg_iss is not None:
                    _sg_iss.record_issued(_caller_id(), seal_n, seal.split("·")[1][:4], clean, t["last_eid"], via="mcp")
            except Exception:
                pass
    ok_saved = isinstance(saved, dict) and saved.get("ok") is not False
    _audit_failed_mcp = False
    if ok_saved and not _worker_seal and state.get("had_first_turn") and not same:
        try:
            _n_s2 = str((_open_ctx or _matched or {}).get("nonce") or "")
            if _n_s2:
                from app import ctx_canary as _cc_s2
                from app.turn_layer import echo_state as _echo_s2
                _aud_uid2, _ = _turn_user_and_chain()
                _aud_uid2 = _aud_uid2 or _caller_id() or ""
                _aud_seq = int((_open_ctx or _matched or {}).get("audit_seq") or 0)
                _echoed_audit = str((_echo_s2() or {}).get("audit_nonce") or "").strip()
                _aud_v = "skip"
                if _aud_seq and not (state.get("compressed") or state.get("context_reset")):
                    _aud_v = _cc_s2.verify_audit(
                        _aud_uid2, state.get("agent_token") or "", session_id or "mcp", _aud_seq, _echoed_audit,
                    )
                _cc_s2.record_commit(
                    _aud_uid2, state.get("agent_token") or "", session_id or "mcp",
                    seal_n=int(seal_n or 0), base_ref=state.get("base_ref") or "", preview=user_message or "",
                    nonce=_n_s2, last_seal=state.get("last_seal") or "",
                    low_msg=_is_low(user_message), audited=(_aud_v in ("pass", "fail")),
                )
                if _aud_v == "fail":
                    _audit_failed_mcp = True
        except Exception:
            pass
    state["_audit_failed"] = _audit_failed_mcp
    try:
        with open("/var/log/skv_selfcheck.log", "a") as fh:
            fh.write(json.dumps({"t": int(_time.time()), "user": _caller_id(), "self_check": True, "cited": len(cited), "facts": len(facts), "cubes": len(cubes)}) + "\n")
    except Exception:
        pass
    t["verdict"] = "pass" if ok_saved else "revise"
    if isinstance(saved, dict) and saved.get("status") == "revise":
        t["verdict"] = "revise"
    state["clean"] = clean
    state["cited"] = cited
    state["pc"] = pc
    state["seal_n"] = seal_n
    state["seal"] = seal
    state["final"] = final
    state["drawn"] = drawn
    state["saved"] = saved
    state["ok_saved"] = ok_saved
    return state

def _turn_core_pack(state):
    """Duties, profile fields, and the empty second-look slots."""
    saved = state["saved"]
    ok_saved = state["ok_saved"]
    seal_n = state["seal_n"]
    msg_ref = state["msg_ref"]
    user_message = state["user_message"]
    same = state["same"]
    pc = state["pc"]
    compact = state["compact"]
    t = state["t"]
    clean = state["clean"]
    session_id = state["session_id"]
    duties = []
    if isinstance(saved, dict):
        for k in ("cube_duty", "duties", "duty_errors", "reminders", "task_cube"):
            if saved.get(k):
                duties.append(_shrink(saved.get(k), 300))
        _append_rules_once(duties, saved)
        if saved.get("status") == "revise" and saved.get("profile_errors"):
            ok_saved = False
    mt = _tw_turn(ok_saved, seal_n if ok_saved else 0, _msg_ref_span(msg_ref, user_message) if not same else 0)
    _sd = saved.get("summary_due") if isinstance(saved, dict) else None
    if isinstance(_sd, dict) and _sd.get("l1_pending", 0) >= 20:   # overdue L1: lift it to the top of duties with ready ids
        duties.insert(0, {"id": "l1_overdue", "kind": "summary", "do": _sd.get("l1"), "source_event_ids": _sd.get("l1_source_event_ids")})
    if isinstance(saved, dict) and saved.get("rate_missed"):
        duties.insert(0, saved["rate_missed"])
    if mt and not state.get("had_first_turn"):
        duties.insert(0, mt)
    prof = profile_pass_fields(pc, saved if isinstance(saved, dict) else None)
    if isinstance(saved, dict):
        for d in saved.get("profile_duties") or []:
            duties.append(d)
    _pr = _profile_rel(user_message, clean, session_id, compact, count_turn=(not bool(state.get("had_first_turn"))))
    prof_extra = {k: _pr.pop(k) for k in ("profile_digest", "profile_strict") if k in _pr}
    prof_extra["profile_version"] = _pr.get("profile_version")
    prof.update({k: v for k, v in _pr.items() if k != "profile_duties"})
    _slq, _sls, _slh = [], {}, {}
    t["tool_text"] = ""
    state["duties"] = duties
    state["ok_saved"] = ok_saved
    state["prof"] = prof
    state["prof_extra"] = prof_extra
    state["_slq"] = _slq
    state["_sls"] = _sls
    state["_slh"] = _slh
    return state

def _turn_core_render(state):
    """Full turn JSON response (compact mode removed)."""
    ok_saved = state["ok_saved"]
    _slh = state["_slh"]
    t = state["t"]
    saved = state["saved"]
    seal = state["seal"]
    cited = state["cited"]
    facts = state["facts"]
    _nim = state["_nim"]
    cubes = state["cubes"]
    checklist = state["checklist"]
    duties = state["duties"]
    drawn = state["drawn"]
    user_message = state["user_message"]
    clean = state["clean"]
    session_id = state["session_id"]
    prof = state["prof"]
    _rc = state["_rc"]
    l1_summary = state["l1_summary"]
    verbose = state["verbose"]
    _with_gap = state["_with_gap"]
    _slq = state["_slq"]
    prof_extra = state["prof_extra"]
    _sls = state["_sls"]
    _br = _board_relevant(user_message, clean, session_id)
    _omit_empty_cubes = bool(state.get("had_first_turn")) and not cubes
    r = {**_slh, "verdict": t["verdict"], "saved": ok_saved, "event_id": (saved or {}).get("event_id") if isinstance(saved, dict) else None,
         "updated": bool(saved.get("updated")) if isinstance(saved, dict) else False,
         "seal": seal if ok_saved else None, "cited_ok": cited, "facts": facts, **_nim,
         **({} if _omit_empty_cubes else {"cubes": cubes}), "self_check": checklist,
         "duties": duties, **({"summary_due": saved.get("summary_due")} if isinstance(saved, dict) and saved.get("summary_due") else {}), **_br, **prof, "seal_warning": ("your draft contained a seal you wrote yourself (%s); only the server-issued seal from this field is valid. A seal without a turn call is a violation." % drawn[0][:60]) if drawn else None,
         "supersedes": (saved or {}).get("supersedes") if isinstance(saved, dict) else None,
         **({"portfolio": saved["portfolio"]} if isinstance(saved, dict) and isinstance(saved.get("portfolio"), dict) and saved.get("portfolio") else {}),
         **({"rate_nudged_now": saved["rate_nudged_now"]} if isinstance(saved, dict) and saved.get("rate_nudged_now") else {}),
         **({"second_look_stats": _sls} if _slq and _sls else {}), **(_rc or {})}
    if isinstance(saved, dict) and saved.get("vaulted"):
        r["_vaulted"] = list(saved.get("vaulted") or [])
    if isinstance(saved, dict) and saved.get("rate_nudged_now"):
        try:
            from app.duty_now import store_rate_nudged as _store_rate
            _store_rate(saved["rate_nudged_now"])
        except Exception:
            pass
    if state.get("_audit_failed"):
        r["_audit_failed"] = True
    _recall_into(r, user_message, l1_summary)
    try:
        from app.turn_pack import copy_l1_error
        r = copy_l1_error(r, saved)
    except Exception:
        pass
    _HAD_FIRST_TURN.set(bool(state.get("had_first_turn") or r.get("updated")))
    out = _diet(_with_gap(r), session_id, verbose, clean, checklist, _slq, prof_extra, facts, cited)
    if isinstance(out, dict):
        from app.turn_layer import mark_skipped_step1 as _mark_s1
        _mark_s1(
            out,
            had_first=bool(state.get("had_first_turn")),
            has_draft=bool(str(state.get("draft") or state.get("answer") or "").strip()),
            agent=state.get("agent_token") or "",
            session=state.get("session_id") or "",
            uid=_caller_id() or "",
        )
    return _dumps_turn(out)


def turn_stats(days: float = 1.0) -> str:
    """Sizes of your turn responses by mode (full/compact), confirmed use of facts, and second_look stats. Read-only."""
    u = _caller_id() or "env"
    try:
        sl = _SLQ.stats(COMPACT_DB, u)
    except Exception:
        sl = {}
    gaps = 0
    try:
        _sg_st = _gap_mod()
        if _sg_st is not None:
            gaps = _sg_st.totals_for_user(u)
    except Exception:
        gaps = 0
    try:
        from app import turn_metrics as _tmx
        _ovh = _tmx.summary(u, max(float(days or 1), 1.0))
    except Exception:
        _ovh = {}
    return _dumps({"turn_diet": _DIET.stats(COMPACT_DB, u, float(days or 1)), "second_look_stats": sl, "unsealed_gaps_total": gaps, "overhead": _ovh, "config": {k: _DIET.cfg(k) for k in _DIET.DEFAULTS}})


_PHASES = [['turn', 'turn_stats']]
_cursor = {}
_RAW = {}


def register(mcp):
    """Register this module's tools in the original tools/list order."""
    key = id(mcp)
    i = _cursor.get(key, 0)
    if i >= len(_PHASES):
        return
    _cursor[key] = i + 1
    g = globals()
    for name in _PHASES[i]:
        raw = g[name]
        _RAW.setdefault(name, raw)
        g[name] = mcp.tool()(raw)


