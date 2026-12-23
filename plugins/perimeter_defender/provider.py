"""Home Perimeter Defender plugin — daily defensive LAN security auditor.

Reads a strictly validated read-only JSON audit report produced by the isolated,
zero-capability host systemd probe (`scripts/sloth_perimeter_audit.py` using
unprivileged `nmap -sT -sV` + passive local NSE scripts).

Provides:
- Admin Dashboard Kill Switch (`scan_enabled`, safe-by-default `False`) stored in
  `data/guard_control/policy.json` (`0644`) so the host cron probe checks it before
  sending a single packet.
- Shared opt-in scan targets allowlist (`targets`) managed from Home LAN Radar (`lan_radar`)
  or added/removed directly inside the Perimeter Guard tab. Only explicitly added devices
  are ever probed by nmap.
- Dynamic security scoring (0-100, Grade A-F) excluding allowlisted findings.
- Calm, event-driven e-ink notifications for new HIGH risks, new open ports/MEDIUM
  risks, and patched-risk celebrations. Stays completely dormant when no report exists.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core.persistence import atomic_write_json
from app.core.plugin_base import BasePlugin, PluginContext, Scenario
from app.models import sanitize_caption

logger = logging.getLogger(__name__)

MAX_REPORT_BYTES = 512 * 1024
SEVERITY_RANK = {"HIGH": 0, "MEDIUM": 1, "INFO": 2}
SEVERITY_PENALTY = {"HIGH": 25, "MEDIUM": 10, "INFO": 0}
MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _to_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _normalize_mac(raw: Any) -> str | None:
    cleaned = str(raw or "").strip().lower().replace("-", ":")
    parts = cleaned.split(":")
    if len(parts) == 6:
        cleaned = ":".join(p.zfill(2) for p in parts)
    if not MAC_RE.match(cleaned) or cleaned in {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}:
        return None
    return cleaned


def _validate_private_ip(raw: Any) -> str | None:
    try:
        ip = ipaddress.IPv4Address(str(raw or "").strip())
    except ValueError:
        return None
    if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast:
        return None
    return str(ip)


def _compute_score_and_grade(findings: list[dict[str, Any]]) -> tuple[int, str]:
    penalty = sum(
        SEVERITY_PENALTY.get(str(f.get("severity", "INFO")).upper(), 0)
        for f in findings
    )
    score = max(0, min(100, 100 - penalty))
    if score >= 90:
        return score, "A"
    if score >= 80:
        return score, "B"
    if score >= 65:
        return score, "C"
    if score >= 50:
        return score, "D"
    return score, "F"


def _clean_text(raw: Any, max_len: int = 120) -> str:
    text = sanitize_caption(str(raw or ""), max_length=max_len)
    if text in {"Loading caffeine...", "Still compiling..."}:
        return ""
    return text


class Plugin(BasePlugin):
    """Defensive Home Perimeter Defender plugin backed by a read-only host audit report."""

    def _state_file(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("state_path"):
            return Path(str(settings["state_path"]))
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data / "perimeter_defender_state.json"
        return self.plugin_dir.parent.parent / "data" / "perimeter_defender_state.json"

    def _guard_policy_file(self, settings: dict[str, Any] | None = None) -> Path:
        if settings and settings.get("guard_policy_path"):
            return Path(str(settings["guard_policy_path"]))
        app_data = Path("/app/data")
        if app_data.is_dir():
            return app_data / "guard_control" / "policy.json"
        return self.plugin_dir.parent.parent / "data" / "guard_control" / "policy.json"

    def _load_state(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        path = self._state_file(settings)
        default_state: dict[str, Any] = {
            "version": 1,
            "last_ingested_scanned_at": "",
            "last_active_finding_ids": [],
            "allowlisted": {},  # finding_id -> {id, title, host_ip, port, severity, reason, added_at}
            "active_event": None,
        }
        if not path.exists():
            return default_state
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(default_state)
                merged.update(raw)
                if not isinstance(merged.get("allowlisted"), dict):
                    merged["allowlisted"] = {}
                return merged
        except Exception as exc:
            logger.warning("Failed to read perimeter_defender state %s: %s", path, exc)
        return default_state

    def _save_state(self, state: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
        atomic_write_json(self._state_file(settings), state)

    def _load_guard_policy(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        path = self._guard_policy_file(settings)
        default_policy: dict[str, Any] = {
            "version": 2,
            "scan_enabled": False,
            "targets": [],
        }
        if not path.exists():
            return default_policy
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {
                    "version": 2,
                    "scan_enabled": raw.get("scan_enabled") is True,
                    "targets": raw.get("targets") if isinstance(raw.get("targets"), list) else [],
                    "updated_at": str(raw.get("updated_at") or ""),
                }
        except Exception as exc:
            logger.warning("Failed to read guard policy %s: %s", path, exc)
        return default_policy

    def _save_guard_policy(self, policy: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
        path = self._guard_policy_file(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o755)
        except OSError:
            pass
        atomic_write_json(path, policy)
        try:
            os.chmod(path, 0o644)
        except OSError:
            pass

    def _read_report(
        self, report_path_str: str, now_utc: datetime, stale_hours: float
    ) -> tuple[str, dict[str, Any] | None, int | None]:
        """Validate and parse the read-only host audit JSON report."""
        path = Path(str(report_path_str or "/app/guard/report.json"))
        if not path.exists() or not path.is_file():
            return "not_configured", None, None

        try:
            size = path.stat().st_size
            if size <= 0 or size > MAX_REPORT_BYTES:
                logger.warning("perimeter_defender report size out of bounds (%d B): %s", size, path)
                return "invalid", None, None
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("perimeter_defender report unreadable (%s): %s", path, exc)
            return "invalid", None, None

        if not isinstance(raw, dict) or not isinstance(raw.get("findings"), list):
            return "invalid", None, None

        scanned_dt = _parse_iso(raw.get("scanned_at"))
        if scanned_dt is None:
            return "invalid", None, None

        age_seconds = max(0, int((now_utc - scanned_dt).total_seconds()))

        clean_findings: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in raw["findings"][:512]:
            if not isinstance(item, dict):
                continue
            fid = _clean_text(item.get("id"), max_len=96)
            if not fid or fid in seen_ids:
                continue
            ip_str = str(item.get("host_ip") or "").strip()
            try:
                ip_str = str(ipaddress.IPv4Address(ip_str))
            except ValueError:
                continue
            sev = str(item.get("severity") or "INFO").upper()
            if sev not in SEVERITY_RANK:
                sev = "INFO"
            try:
                port_num = int(item.get("port", 0))
            except (TypeError, ValueError):
                port_num = 0
            seen_ids.add(fid)
            clean_findings.append(
                {
                    "id": fid,
                    "rule_id": _clean_text(item.get("rule_id") or "finding", max_len=48),
                    "severity": sev,
                    "host_ip": ip_str,
                    "hostname": _clean_text(item.get("hostname"), max_len=64),
                    "port": max(0, min(65535, port_num)),
                    "service": _clean_text(item.get("service"), max_len=64),
                    "title": _clean_text(item.get("title"), max_len=80) or f"Finding on {ip_str}:{port_num}",
                    "summary": _clean_text(item.get("summary"), max_len=180),
                    "remediation": _clean_text(item.get("remediation"), max_len=180),
                }
            )

        clean_findings.sort(
            key=lambda f: (
                SEVERITY_RANK.get(f["severity"], 9),
                f["host_ip"],
                int(f["port"]),
                f["rule_id"],
            )
        )

        counts_raw = raw.get("counts") if isinstance(raw.get("counts"), dict) else {}
        hosts_list = raw.get("hosts") if isinstance(raw.get("hosts"), list) else []
        target_ips = [
            str(ip) for ip in (raw.get("target_ips") or [])[:128]
            if isinstance(ip, str)
        ]

        parsed = {
            "version": int(raw.get("version", 1)),
            "scanner": _clean_text(raw.get("scanner") or "nmap", max_len=32),
            "scanned_at": scanned_dt.isoformat(),
            "host_ip": _clean_text(raw.get("host_ip"), max_len=32),
            "subnet": _clean_text(raw.get("subnet"), max_len=32),
            "target_ips": target_ips,
            "target_count": int(raw.get("target_count", len(target_ips))),
            "hosts_up": int(counts_raw.get("hosts_up", len(hosts_list))),
            "open_ports": int(counts_raw.get("open_ports", 0)),
            "findings": clean_findings,
        }

        max_age_sec = int(max(1.0, stale_hours) * 3600)
        if age_seconds > max_age_sec:
            return "stale", parsed, age_seconds
        return "active", parsed, age_seconds

    def _ingest_report(
        self,
        state: dict[str, Any],
        report: dict[str, Any],
        now_utc: datetime,
        settings: dict[str, Any],
    ) -> bool:
        """Compare fresh daily audit report against prior findings and raise event if changed."""
        scan_iso = report["scanned_at"]
        if state.get("last_ingested_scanned_at") == scan_iso:
            return False

        allowlisted: dict[str, Any] = state.get("allowlisted") or {}
        active_findings = [f for f in report["findings"] if f["id"] not in allowlisted]
        active_ids = [f["id"] for f in active_findings]
        prev_ids = set(state.get("last_active_finding_ids") or [])
        had_prior_scan = bool(state.get("last_ingested_scanned_at"))

        new_findings = [f for f in active_findings if f["id"] not in prev_ids]
        patched_ids = [fid for fid in prev_ids if fid not in set(active_ids) and fid not in allowlisted]

        alert_high = bool(settings.get("alert_high_risks", True))
        alert_new_ports = bool(settings.get("alert_new_ports", True))
        celebrate_patched = bool(settings.get("celebrate_patched", True))
        display_min = max(1.0, float(settings.get("event_display_minutes", 10)))

        score, grade = _compute_score_and_grade(active_findings)
        expires = (now_utc + timedelta(minutes=display_min)).isoformat()
        now_iso = now_utc.isoformat()

        high_new = [f for f in new_findings if f["severity"] == "HIGH"]
        med_new = [f for f in new_findings if f["severity"] == "MEDIUM"]

        new_event: dict[str, Any] | None = None
        if high_new and alert_high:
            top = high_new[0]
            new_event = {
                "type": "critical_alert",
                "finding_id": top["id"],
                "title": top["title"],
                "host_ip": top["host_ip"],
                "hostname": top["hostname"],
                "port": top["port"],
                "service": top["service"],
                "high_count": sum(1 for f in active_findings if f["severity"] == "HIGH"),
                "score": score,
                "grade": grade,
                "created_at": now_iso,
                "expires_at": expires,
                "acknowledged": False,
                "event_signature": f"guard:high:{top['id']}:{scan_iso[:16]}",
            }
        elif med_new and alert_new_ports:
            top = med_new[0]
            new_event = {
                "type": "risk_warning",
                "finding_id": top["id"],
                "title": top["title"],
                "host_ip": top["host_ip"],
                "hostname": top["hostname"],
                "port": top["port"],
                "service": top["service"],
                "medium_count": sum(1 for f in active_findings if f["severity"] == "MEDIUM"),
                "score": score,
                "grade": grade,
                "created_at": now_iso,
                "expires_at": expires,
                "acknowledged": False,
                "event_signature": f"guard:med:{top['id']}:{scan_iso[:16]}",
            }
        elif had_prior_scan and patched_ids and celebrate_patched:
            new_event = {
                "type": "shield_patched",
                "patched_count": len(patched_ids),
                "score": score,
                "grade": grade,
                "created_at": now_iso,
                "expires_at": expires,
                "acknowledged": False,
                "event_signature": f"guard:patched:{len(patched_ids)}:{scan_iso[:16]}",
            }

        state["last_ingested_scanned_at"] = scan_iso
        state["last_active_finding_ids"] = active_ids
        if new_event is not None:
            state["active_event"] = new_event
        return True

    def _build_event_context(
        self,
        event: dict[str, Any],
        now_utc: datetime,
        ambient: dict[str, Any],
    ) -> PluginContext | None:
        if not event or event.get("acknowledged"):
            return None
        expires_dt = _parse_iso(event.get("expires_at"))
        if expires_dt is None or now_utc >= expires_dt:
            return None

        ev_type = event.get("type", "")
        sig = str(event.get("event_signature") or "")

        if ev_type == "critical_alert":
            host = event.get("hostname") or event.get("host_ip") or "LAN host"
            port = event.get("port", "")
            title = event.get("title") or "High-risk port exposed"
            return PluginContext(
                badge="SEC ALERT",
                summary=f"Perimeter Guard detected a HIGH security risk: {title} ({host}:{port}).",
                details=(
                    f"Daily LAN security audit flagged a HIGH risk: {title} on {host} port {port} "
                    f"(Grade {event.get('grade', '?')}, {event.get('score', 0)}/100). "
                    "Alert the user calmly and clearly in <= 70 plain ASCII chars."
                ),
                preferred_emotion="critical_alert",
                info_line=sanitize_caption(f"HIGH {host}:{port}", max_length=22),
                event_signature=sig,
                ambient_data=ambient,
                fallback_captions=[
                    f"High risk found on {host}:{port}. Check Perimeter Guard!",
                    f"Shield up! Exposed service on {host}:{port}.",
                    f"Perimeter alert: lock down {host}:{port} soon.",
                ],
                stat_deltas={"stress": 10, "focus": 5, "morale": -4},
            )

        if ev_type == "risk_warning":
            host = event.get("hostname") or event.get("host_ip") or "LAN host"
            port = event.get("port", "")
            title = event.get("title") or "New network exposure"
            return PluginContext(
                badge="SEC WARN",
                summary=f"Perimeter Guard noticed a new risk: {title} ({host}:{port}).",
                details=(
                    f"Daily LAN security audit flagged a MEDIUM risk or newly opened port: "
                    f"{title} on {host} port {port} (Grade {event.get('grade', '?')}). "
                    "Mention it calmly with a witty watchman tone."
                ),
                preferred_emotion="risk_warning",
                info_line=sanitize_caption(f"PORT {host}:{port}", max_length=22),
                event_signature=sig,
                ambient_data=ambient,
                fallback_captions=[
                    f"New open port spotted on {host}:{port}. Expected?",
                    f"Perimeter check: review {host}:{port} in Admin UI.",
                    f"Watchman note: {host}:{port} popped up in audit.",
                ],
                stat_deltas={"stress": 5, "focus": 4, "curiosity": 1},
            )

        if ev_type == "shield_patched":
            n = int(event.get("patched_count", 1))
            grade = event.get("grade", "A")
            score = event.get("score", 100)
            plural = "risk" if n == 1 else "risks"
            return PluginContext(
                badge="PATCHED",
                summary=f"{n} home network security {plural} patched! Grade is now {grade} ({score}/100).",
                details=(
                    f"Home Perimeter Defender confirmed {n} previously flagged {plural} disappeared "
                    f"in today's audit. Celebrate the cleaner Grade {grade} ({score}/100) network!"
                ),
                preferred_emotion="shield_patched",
                info_line=sanitize_caption(f"GRADE {grade} ({score}/100)", max_length=22),
                event_signature=sig,
                ambient_data=ambient,
                fallback_captions=[
                    f"Patched {n} {plural}! Home LAN is Grade {grade} now.",
                    f"Shield polished! Grade {grade} ({score}/100) perimeter.",
                    f"Risk closed! Coffee tastes better on a Grade {grade} LAN.",
                ],
                stat_deltas={"stress": -8, "morale": 7, "discipline": 1},
            )

        return None

    async def fetch_context(
        self, now: datetime, settings: dict[str, Any]
    ) -> PluginContext | None:
        now_utc = _to_utc(now)
        report_path = str(settings.get("report_path") or "/app/guard/report.json")
        stale_hours = float(settings.get("stale_report_hours", 36))

        status, report, _ = self._read_report(report_path, now_utc, stale_hours)
        if status != "active" or report is None:
            # Stay completely dormant when probe is not configured or report is stale
            return None

        state = self._load_state(settings)
        if self._ingest_report(state, report, now_utc, settings):
            self._save_state(state, settings)

        allowlisted = state.get("allowlisted") or {}
        active_findings = [f for f in report["findings"] if f["id"] not in allowlisted]
        score, grade = _compute_score_and_grade(active_findings)
        high_n = sum(1 for f in active_findings if f["severity"] == "HIGH")
        med_n = sum(1 for f in active_findings if f["severity"] == "MEDIUM")

        ambient = {
            "perimeter_grade": grade,
            "perimeter_score": score,
            "perimeter_high": high_n,
            "perimeter_medium": med_n,
        }

        ev_ctx = self._build_event_context(state.get("active_event") or {}, now_utc, ambient)
        if ev_ctx is not None:
            return ev_ctx

        # Nominal / ambient mode: share perimeter grade without overriding sloth's costume
        return PluginContext(
            badge="SHIELD",
            summary=f"Home perimeter Grade {grade} ({score}/100): {high_n} high, {med_n} medium findings.",
            details="",
            preferred_emotion="perimeter_ok",
            triggers_costume=False,
            ambient_data=ambient,
            fallback_captions=[f"Home perimeter Grade {grade} ({score}/100)."],
        )

    # ---- Policy & Allowlist Mutations ----

    def set_kill_switch(
        self, enabled: bool, now: datetime | None = None, settings: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        now_utc = _to_utc(now)
        policy = self._load_guard_policy(settings)
        policy["scan_enabled"] = bool(enabled)
        policy["updated_at"] = now_utc.isoformat()
        self._save_guard_policy(policy, settings)
        return policy

    def allowlist_finding(
        self,
        finding_id: str,
        meta: dict[str, Any] | None = None,
        now: datetime | None = None,
        settings: dict[str, Any] | None = None,
    ) -> None:
        fid = _clean_text(finding_id, max_len=96)
        if not fid:
            raise ValueError("Invalid finding_id")
        now_utc = _to_utc(now)
        state = self._load_state(settings)
        allowlisted = state.setdefault("allowlisted", {})
        info = meta or {}
        allowlisted[fid] = {
            "id": fid,
            "title": _clean_text(info.get("title") or fid, max_len=80),
            "host_ip": _clean_text(info.get("host_ip"), max_len=32),
            "port": int(info.get("port") or 0),
            "severity": str(info.get("severity") or "MEDIUM").upper(),
            "added_at": now_utc.isoformat(),
        }
        ev = state.get("active_event")
        if isinstance(ev, dict) and ev.get("finding_id") == fid:
            ev["acknowledged"] = True
        self._save_state(state, settings)

    def unallowlist_finding(
        self, finding_id: str, settings: dict[str, Any] | None = None
    ) -> None:
        fid = _clean_text(finding_id, max_len=96)
        state = self._load_state(settings)
        (state.setdefault("allowlisted", {})).pop(fid, None)
        self._save_state(state, settings)

    def add_target(
        self,
        ip: str = "",
        mac: str = "",
        label: str = "",
        now: datetime | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw_ip = str(ip or "").strip()
        valid_ip = _validate_private_ip(raw_ip) if raw_ip else None
        if raw_ip and not valid_ip:
            raise ValueError(f"Invalid RFC1918 private IPv4 address: {raw_ip!r}")
        norm_mac = _normalize_mac(mac) if str(mac or "").strip() else None
        if not valid_ip and not norm_mac:
            raise ValueError("Provide a valid RFC1918 private IPv4 address or MAC address.")

        now_utc = _to_utc(now)
        policy = self._load_guard_policy(settings)
        targets = [
            t
            for t in (policy.get("targets") or [])
            if isinstance(t, dict)
            and not (norm_mac and _normalize_mac(t.get("mac", "")) == norm_mac)
            and not (valid_ip and str(t.get("ip") or "").strip() == valid_ip)
        ]
        clean_label = _clean_text(label, max_len=48) or valid_ip or norm_mac or "Device"
        targets.append(
            {
                "mac": norm_mac or "",
                "ip": valid_ip or "",
                "label": clean_label,
                "added_at": now_utc.isoformat(),
            }
        )
        policy["version"] = 2
        policy["targets"] = targets
        policy["updated_at"] = now_utc.isoformat()
        self._save_guard_policy(policy, settings)
        return policy

    def remove_target(
        self, key: str, now: datetime | None = None, settings: dict[str, Any] | None = None
    ) -> None:
        norm = _normalize_mac(key)
        clean_key = str(key or "").strip()
        now_utc = _to_utc(now)
        policy = self._load_guard_policy(settings)
        policy["version"] = 2
        policy["targets"] = [
            t
            for t in (policy.get("targets") or [])
            if isinstance(t, dict)
            and (
                (_normalize_mac(t.get("mac", "")) != norm)
                if norm
                else (str(t.get("ip") or "").strip() != clean_key)
            )
        ]
        policy["updated_at"] = now_utc.isoformat()
        self._save_guard_policy(policy, settings)

    def dismiss_active_event(self, settings: dict[str, Any] | None = None) -> None:
        state = self._load_state(settings)
        ev = state.get("active_event")
        if isinstance(ev, dict):
            ev["acknowledged"] = True
        self._save_state(state, settings)

    # ---- Generic ByteSloth Declarative UI & Action Bridge ----

    @staticmethod
    def _format_ago(seconds: int | None) -> str:
        if seconds is None:
            return "never"
        if seconds < 60:
            return f"{seconds}s ago"
        mins = seconds // 60
        if mins < 60:
            return f"{mins}m ago"
        hours = mins // 60
        if hours < 48:
            return f"{hours}h {mins % 60}m ago"
        return f"{hours // 24}d ago"

    def get_ui_state(self, now: datetime, settings: dict[str, Any]) -> dict[str, Any]:
        """Return generic declarative `two_column_tracker` JSON view for ByteSloth core."""
        now_utc = _to_utc(now)
        report_path = str(settings.get("report_path") or "/app/guard/report.json")
        stale_hours = float(settings.get("stale_report_hours", 36))

        status, report, age_seconds = self._read_report(report_path, now_utc, stale_hours)
        state = self._load_state(settings)
        policy = self._load_guard_policy(settings)

        if status == "active" and report is not None:
            if self._ingest_report(state, report, now_utc, settings):
                self._save_state(state, settings)

        scan_enabled = bool(policy.get("scan_enabled", False))
        targets_list = [t for t in (policy.get("targets") or []) if isinstance(t, dict)]
        allowlisted_map: dict[str, Any] = state.get("allowlisted") or {}

        all_findings = report["findings"] if report else []
        active_findings = [f for f in all_findings if f["id"] not in allowlisted_map]
        score, grade = _compute_score_and_grade(active_findings)
        high_n = sum(1 for f in active_findings if f["severity"] == "HIGH")
        med_n = sum(1 for f in active_findings if f["severity"] == "MEDIUM")

        if not scan_enabled:
            status_text = "Scans Paused (Kill Switch)"
            status_tone = "warn"
        elif status == "active":
            status_text = f"Armed · Grade {grade} ({score}/100)"
            status_tone = "ok" if high_n == 0 else "warn"
        elif status == "stale":
            status_text = f"Armed · Report Stale ({self._format_ago(age_seconds)})"
            status_tone = "warn"
        elif status == "invalid":
            status_text = "Invalid Report - Dormant"
            status_tone = "warn"
        else:
            status_text = "Armed · Awaiting First Scan"
            status_tone = "muted"

        if not scan_enabled:
            badge = "OFF"
        elif high_n > 0:
            badge = f"!{high_n}"
        elif status == "active":
            badge = grade
        else:
            badge = "--"

        # Prominent 1-click Kill Switch banner ALWAYS accessible at the top
        if not scan_enabled:
            banner = {
                "text": (
                    "KILL SWITCH ACTIVE: Daily nmap scans are PAUSED (0 packets sent). "
                    "Add devices to Scan Targets below or in Home Radar, then arm when ready."
                ),
                "tone": "warn",
                "action": {
                    "name": "set_kill_switch",
                    "label": "Enable Nmap Scans",
                    "payload": {"enabled": True},
                },
            }
        elif not targets_list:
            banner = {
                "text": (
                    "Daily Nmap Audit: ARMED, but 0 scan targets selected (0 packets sent). "
                    "Add devices below or in Home Radar."
                ),
                "tone": "warn",
                "action": {
                    "name": "set_kill_switch",
                    "label": "Kill Switch: Pause Scans",
                    "payload": {"enabled": False},
                },
            }
        else:
            banner = {
                "text": (
                    f"Daily Nmap Audit: ARMED (03:30 daily · scanning {len(targets_list)} selected device(s) only). "
                    "Use the Kill Switch anytime to pause."
                ),
                "tone": "ok",
                "action": {
                    "name": "set_kill_switch",
                    "label": "Kill Switch: Pause Scans",
                    "payload": {"enabled": False},
                },
            }

        # Left panel: Active security findings
        left_items: list[dict[str, Any]] = []
        for f in active_findings:
            sev = f["severity"]
            host_disp = f"{f['hostname']} ({f['host_ip']})" if f["hostname"] else f["host_ip"]
            meta_parts = [f"{host_disp}:{f['port']}/tcp"]
            if f["service"]:
                meta_parts.append(f["service"])
            if f["summary"]:
                meta_parts.append(f["summary"])
            if f["remediation"]:
                meta_parts.append(f"Tip: {f['remediation']}")

            left_items.append(
                {
                    "id": f["id"],
                    "title": f["title"],
                    "highlight": "warn" if sev == "HIGH" else "",
                    "time_label": f"port {f['port']}",
                    "meta": " · ".join(meta_parts),
                    "tags": [
                        {
                            "text": sev,
                            "tone": "warn" if sev in {"HIGH", "MEDIUM"} else "muted",
                        }
                    ],
                    "actions": [
                        {
                            "name": "allowlist",
                            "label": "Allowlist ->",
                            "style": "secondary",
                            "payload": {
                                "finding_id": f["id"],
                                "title": f["title"],
                                "host_ip": f["host_ip"],
                                "port": f["port"],
                                "severity": sev,
                            },
                        }
                    ],
                }
            )

        # Right panel: Opt-in Scan Targets + Allowlisted findings
        right_items: list[dict[str, Any]] = []

        if targets_list:
            sub_items = []
            for tgt in targets_list:
                mac = str(tgt.get("mac") or "")
                ip = str(tgt.get("ip") or "")
                label = str(tgt.get("label") or ip or mac or "Device")
                meta_bits = [b for b in (ip, mac) if b]
                sub_items.append(
                    {
                        "title": label,
                        "meta": f"({' · '.join(meta_bits)})" if meta_bits else "",
                        "actions": [
                            {
                                "name": "remove_target",
                                "label": "Remove",
                                "style": "ghost",
                                "payload": {"key": mac or ip},
                            }
                        ],
                    }
                )
            right_items.append(
                {
                    "id": "nmap_targets",
                    "title": "Scan Target Devices",
                    "highlight": "",
                    "time_label": f"{len(targets_list)} device(s)",
                    "meta": "Only these devices are scanned by nmap (MAC + IP resolved). Manage in Home Radar or below.",
                    "tags": [{"text": "SCAN TARGETS", "tone": "ok"}],
                    "sub_items": sub_items,
                }
            )

        for fid, entry in sorted(allowlisted_map.items()):
            title = str(entry.get("title") or fid)
            host_ip = str(entry.get("host_ip") or "")
            port = entry.get("port")
            sev = str(entry.get("severity") or "MEDIUM")
            right_items.append(
                {
                    "id": fid,
                    "title": title,
                    "highlight": "muted",
                    "time_label": f"port {port}" if port else "",
                    "meta": f"{host_ip}:{port}" if host_ip and port else fid,
                    "tags": [{"text": f"ALLOWLISTED ({sev})", "tone": "muted"}],
                    "actions": [
                        {
                            "name": "unallowlist",
                            "label": "<- Re-evaluate",
                            "style": "ghost",
                            "payload": {"finding_id": fid},
                        }
                    ],
                }
            )

        left_empty = (
            "No active security findings! Your scanned targets look clean."
            if status == "active"
            else (
                "No audit report yet. Add target devices in Home Radar or below, install nmap & the host probe, "
                "then click Enable Nmap Scans above."
            )
        )

        allowlisted_list = [
            {"id": fid, **entry} for fid, entry in sorted(allowlisted_map.items())
        ]

        return {
            "badge": badge,
            "status_text": status_text,
            "status_tone": status_tone,
            "show_setup_guide": status != "active",
            "meta": [
                {"label": "Kill Switch", "value": "ARMED" if scan_enabled else "PAUSED"},
                {"label": "Grade", "value": f"{grade} ({score}/100)" if status == "active" else "--"},
                {"label": "Subnet", "value": (report.get("subnet") if report else "") or "--"},
                {
                    "label": "Hosts / Ports",
                    "value": f"{report['hosts_up']} / {report['open_ports']}" if report else "--",
                },
                {"label": "Targets", "value": f"{len(targets_list)} device(s)"},
                {"label": "Last Audit", "value": self._format_ago(age_seconds)},
            ],
            "banner": banner,
            "left_count": f"{high_n} high · {med_n} med",
            "left_empty": left_empty,
            "left_items": left_items,
            "right_count": f"{len(targets_list)} target · {len(allowlisted_map)} allow",
            "right_empty": (
                "No scan targets or allowlisted findings yet. Add devices with 'Add to Scan' in "
                "Home Radar or '+ Add Target' here."
            ),
            "right_items": right_items,
            "custom_data": {
                "report_status": status,
                "scan_enabled": scan_enabled,
                "grade": grade if status == "active" else "--",
                "score": score if status == "active" else None,
                "high_count": high_n,
                "medium_count": med_n,
                "active_findings": active_findings,
                "allowlisted": allowlisted_list,
                "targets": targets_list,
            },
        }

    def handle_action(
        self,
        action: str,
        payload: dict[str, Any],
        now: datetime,
        settings: dict[str, Any],
    ) -> dict[str, Any]:
        """Dispatch declarative UI actions (`set_kill_switch`, `add_target`, `remove_target`, `allowlist`, `unallowlist`, `dismiss`)."""
        if action == "set_kill_switch":
            enabled = bool(payload.get("enabled", False))
            self.set_kill_switch(enabled, now=now, settings=settings)
            msg = (
                "Nmap daily scans ARMED (will scan selected targets only)"
                if enabled
                else "Kill Switch engaged: all nmap scans PAUSED"
            )
        elif action == "allowlist":
            fid = str(payload.get("finding_id") or "")
            self.allowlist_finding(fid, meta=payload, now=now, settings=settings)
            msg = "Finding moved to Allowlisted"
        elif action == "unallowlist":
            fid = str(payload.get("finding_id") or "")
            self.unallowlist_finding(fid, settings=settings)
            msg = "Finding restored to Active Security Findings"
        elif action == "add_target":
            ip = str(payload.get("ip") or "")
            mac = str(payload.get("mac") or "")
            label = str(payload.get("label") or "")
            self.add_target(ip=ip, mac=mac, label=label, now=now, settings=settings)
            msg = f"Added {label or ip or mac} to Perimeter Guard scan targets"
        elif action == "remove_target":
            key = str(payload.get("key") or payload.get("mac") or payload.get("ip") or "")
            self.remove_target(key, now=now, settings=settings)
            msg = "Removed device from nmap scan targets"
        elif action == "dismiss":
            self.dismiss_active_event(settings=settings)
            msg = "Security alert banner dismissed"
        else:
            raise ValueError(f"Unknown perimeter_defender action: {action!r}")

        return {
            "message": msg,
            "view": self.get_ui_state(now, settings),
        }

    def get_preview_scenarios(self) -> list[Scenario]:
        return [
            Scenario(
                id="guard_perimeter_ok",
                label="Guard: Grade A Clean",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SHIELD",
                    summary="Daily home perimeter audit passed cleanly: Grade A (100/100), 0 risks.",
                    details="Home Perimeter Defender finished the nightly audit with zero high or medium findings.",
                    preferred_emotion="perimeter_ok",
                    info_line="GRADE A (100/100)",
                    fallback_captions=["Home LAN audited: Grade A (100/100). Coffee time!"],
                ),
            ),
            Scenario(
                id="guard_risk_warning",
                label="Guard: New Open Port",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SEC WARN",
                    summary="Perimeter Guard noticed a new open port on nas.local: 8080/tcp (HTTP Admin).",
                    details="Daily audit spotted an unexpected open port on the local network.",
                    preferred_emotion="risk_warning",
                    info_line="PORT nas.local:8080",
                    fallback_captions=["New open port spotted on nas.local:8080. Expected?"],
                ),
            ),
            Scenario(
                id="guard_critical_alert",
                label="Guard: High Risk!",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="SEC ALERT",
                    summary="Perimeter Guard detected a HIGH risk: Cleartext Telnet open on 192.168.0.44:23.",
                    details="Daily LAN audit flagged cleartext Telnet port 23 open on a local device.",
                    preferred_emotion="critical_alert",
                    info_line="HIGH 192.168.0.44:23",
                    fallback_captions=["High risk found on 192.168.0.44:23. Lock down Telnet!"],
                ),
            ),
            Scenario(
                id="guard_shield_patched",
                label="Guard: Risk Patched!",
                plugin_id=self.manifest.id,
                context=PluginContext(
                    badge="PATCHED",
                    summary="1 home network security risk patched! Grade is now A (100/100).",
                    details="Previously flagged Telnet risk disappeared in today's perimeter audit.",
                    preferred_emotion="shield_patched",
                    info_line="GRADE A (100/100)",
                    fallback_captions=["Risk closed! Home LAN is Grade A (100/100) now."],
                ),
            ),
        ]
