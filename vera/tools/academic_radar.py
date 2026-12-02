"""Otonom Akademik Radar & Hakemlik Takipçisi (PubMed Haftalık Özet + Gmail/Calendar Deadline Alarmı)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

from vera.tools.google_workspace import _require_service, is_google_connected
from vera.tools.registry import ToolContext, ToolDef, ToolRegistry

if TYPE_CHECKING:
    from vera.agent import VeraAgent

logger = logging.getLogger("vera.tools.academic")

DEFAULT_RADAR_TOPICS = (
    "vNOTES",
    "robotic gynecology",
    "isthmocele",
    "placenta accreta spectrum",
)

ACADEMIC_GMAIL_QUERY = (
    'DergiPark OR "Editorial Manager" OR Wiley OR Frontiers OR "peer review" OR "revision"'
)


async def _fetch_pubmed_recent(topics: tuple[str, ...], days: int = 7) -> list[dict[str, Any]]:
    """Queries PubMed E-utilities across target topics for recent publications."""
    days_clean = max(1, min(60, int(days or 7)))
    pmid_topics: dict[str, str] = {}

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for topic in topics:
            try:
                es = await client.get(
                    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
                    params={
                        "db": "pubmed",
                        "term": topic,
                        "reldate": days_clean,
                        "datetype": "pdat",
                        "retmax": 5,
                        "retmode": "json",
                    },
                )
                es.raise_for_status()
                for pid in es.json().get("esearchresult", {}).get("idlist", []):
                    pmid_topics.setdefault(str(pid), topic)
            except Exception as exc:
                logger.debug("PubMed esearch atlandı (%s): %s", topic, exc)

        if not pmid_topics:
            return []

        ids = list(pmid_topics.keys())[:20]
        try:
            sm = await client.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
                params={"db": "pubmed", "id": ",".join(ids), "retmode": "json"},
            )
            sm.raise_for_status()
            res = sm.json().get("result", {})
        except Exception as exc:
            logger.warning("PubMed esummary hatası: %s", exc)
            return []

    papers: list[dict[str, Any]] = []
    for pid in ids:
        item = res.get(pid)
        if not isinstance(item, dict):
            continue
        papers.append(
            {
                "pmid": pid,
                "topic": pmid_topics.get(pid, ""),
                "title": item.get("title", ""),
                "authors": [a.get("name", "") for a in item.get("authors", [])[:3] if a.get("name")],
                "pubdate": item.get("pubdate", ""),
                "journal": item.get("fulljournalname", ""),
                "url": f"https://pubmed.ncbi.nlm.nih.gov/{pid}/",
            }
        )
    return papers


async def execute_weekly_literature_radar(agent: VeraAgent, days: int = 7) -> dict[str, Any]:
    """Fetches last-N-day PubMed studies, curates top 3 in Turkish, and saves for Monday briefing."""
    papers = await _fetch_pubmed_recent(DEFAULT_RADAR_TOPICS, days=days)
    digest_path = agent.settings.memory_dir / "weekly_literature.md"
    now_str = datetime.now(agent.settings.tz).strftime("%Y-%m-%d %H:%M")

    if not papers:
        empty_md = (
            f"# Haftalık Literatür Radarı ({now_str})\n\n"
            f"Son {days} günde ({', '.join(DEFAULT_RADAR_TOPICS)}) konularında yeni PubMed yayını bulunmadı."
        )
        digest_path.write_text(empty_md, encoding="utf-8")
        return {"ok": True, "count": 0, "summary": empty_md}

    summary_text = ""
    if agent.settings.gemini_api_key:
        prompt = (
            "Sen kadın hastalıkları ve doğum (jinekolojik cerrahi) alanında kıdemli akademik asistansın.\n"
            f"Aşağıdaki son {days} gün PubMed makaleleri arasından klinik açıdan EN ÖNEMLİ 3 çalışmayı seç "
            "ve her biri için 2 cümlelik akıcı Türkçe klinik özet + dergi adı + PubMed linki yaz:\n\n"
            f"{json.dumps(papers, ensure_ascii=False, indent=2)}"
        )
        res = await agent.llm.generate_simple(prompt, use_smart=False)
        if res.model != "error" and res.text.strip():
            summary_text = res.text.strip()

    if not summary_text:
        top3 = papers[:3]
        summary_text = "\n".join(
            f"- **{p['title']}** ({p['journal']}, {p['pubdate']}) — {p['url']}" for p in top3
        )

    md = f"# Haftalık Literatür Radarı ({now_str})\n\n{summary_text}\n"
    digest_path.write_text(md, encoding="utf-8")
    agent.memory.append_to_doc("MEMORY.md", f"Haftalık Literatür Radarı ({now_str}): {len(papers)} yeni yayın tarandı.")
    return {"ok": True, "count": len(papers), "summary": summary_text, "path": str(digest_path)}


def _extract_json_array(raw: str) -> list[dict[str, Any]]:
    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    match = re.search(r"\[[\s\S]*\]", cleaned)
    if not match:
        return []
    try:
        parsed = json.loads(match.group(0))
        return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []
    except Exception:
        return []


def register_academic_radar_tools(registry: ToolRegistry) -> None:
    """Registers weekly PubMed radar and editorial/peer-review deadline tracker tools."""

    async def run_weekly_literature_radar(ctx: ToolContext, days: int = 7) -> dict[str, Any]:
        papers = await _fetch_pubmed_recent(DEFAULT_RADAR_TOPICS, days=days)
        digest_path = ctx.settings.memory_dir / "weekly_literature.md"
        now_str = datetime.now(ctx.settings.tz).strftime("%Y-%m-%d %H:%M")

        if not papers:
            summary = f"Son {days} günde ({', '.join(DEFAULT_RADAR_TOPICS)}) konularında yeni PubMed çalışması bulunmadı."
            digest_path.write_text(f"# Haftalık Literatür Radarı ({now_str})\n\n{summary}\n", encoding="utf-8")
            return {"ok": True, "count": 0, "summary": summary}

        summary = ""
        if ctx.llm and ctx.settings.gemini_api_key:
            prompt = (
                f"Son {days} günde PubMed'de bulunan aşağıdaki jinekoloji çalışmalarından klinik açıdan "
                "EN ÖNEMLİ 3 tanesini seç ve Türkçe kısa klinik özetini + PubMed linkini yaz:\n\n"
                f"{json.dumps(papers, ensure_ascii=False, indent=2)}"
            )
            res = await ctx.llm.generate_simple(prompt, use_smart=False)
            if res.model != "error" and res.text.strip():
                summary = res.text.strip()

        if not summary:
            summary = "\n".join(
                f"- **{p['title']}** ({p['journal']}, {p['pubdate']}) — {p['url']}" for p in papers[:3]
            )
        digest_path.write_text(f"# Haftalık Literatür Radarı ({now_str})\n\n{summary}\n", encoding="utf-8")
        return {"ok": True, "count": len(papers), "summary": summary}

    async def scan_academic_deadlines(ctx: ToolContext) -> dict[str, Any]:
        if not is_google_connected(ctx.settings):
            return {"error": "Google Workspace bağlı değil; Gmail/Takvim taraması yapılamadı."}

        def _fetch_mails_and_events() -> tuple[list[dict[str, str]], set[str]]:
            gmail = _require_service(ctx.settings, "gmail", "v1")
            res = gmail.users().messages().list(
                userId="me", q=ACADEMIC_GMAIL_QUERY, maxResults=10
            ).execute()
            mails: list[dict[str, str]] = []
            for m in res.get("messages", []):
                detail = gmail.users().messages().get(
                    userId="me",
                    id=m["id"],
                    format="metadata",
                    metadataHeaders=["From", "Subject", "Date"],
                ).execute()
                hdrs = {
                    h["name"].lower(): h["value"]
                    for h in detail.get("payload", {}).get("headers", [])
                }
                mails.append(
                    {
                        "id": m["id"],
                        "from": hdrs.get("from", ""),
                        "subject": hdrs.get("subject", ""),
                        "date": hdrs.get("date", ""),
                        "snippet": detail.get("snippet", ""),
                    }
                )

            cal = _require_service(ctx.settings, "calendar", "v3")
            now_utc = datetime.now(ctx.settings.tz).isoformat()
            ev_res = cal.events().list(
                calendarId="primary", timeMin=now_utc, q="[AKADEMİK DEADLINE]", singleEvents=True
            ).execute()
            existing = {
                f"{e.get('summary', '')}|{(e.get('start', {}).get('dateTime') or e.get('start', {}).get('date') or '')[:10]}"
                for e in ev_res.get("items", [])
            }
            return mails, existing

        mails, existing_keys = await asyncio.to_thread(_fetch_mails_and_events)
        if not mails:
            return {"ok": True, "mails_scanned": 0, "deadlines": [], "message": "Yeni hakemlik/revizyon maili bulunamadı."}

        extracted: list[dict[str, Any]] = []
        if ctx.llm and ctx.settings.gemini_api_key:
            prompt = (
                "Aşağıdaki akademik hakemlik / dergi e-postalarından yalnızca NET TESLİM TARİHİ (deadline) içerenleri çıkar.\n"
                "Sadece şu JSON dizisini döndür: "
                '[{"title": "Dergi/Makale kısa adı", "deadline_iso": "YYYY-MM-DD", "notes": "kısa not"}]\n'
                "Eğer tarih net değilse o e-postayı atla.\n\n"
                f"{json.dumps(mails, ensure_ascii=False)}"
            )
            llm_res = await ctx.llm.generate_simple(prompt, use_smart=False)
            extracted = _extract_json_array(llm_res.text)

        now_local = datetime.now(ctx.settings.tz)
        added: list[dict[str, Any]] = []

        def _insert_calendar_event(summary: str, date_iso: str, notes: str) -> str:
            cal = _require_service(ctx.settings, "calendar", "v3")
            body = {
                "summary": summary,
                "description": notes,
                "start": {"dateTime": f"{date_iso}T09:00:00", "timeZone": ctx.settings.timezone},
                "end": {"dateTime": f"{date_iso}T10:00:00", "timeZone": ctx.settings.timezone},
            }
            created = cal.events().insert(calendarId="primary", body=body).execute()
            return created.get("htmlLink", "")

        for item in extracted:
            dl_date = (item.get("deadline_iso") or "").strip()[:10]
            title = (item.get("title") or "").strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", dl_date) or not title:
                continue
            summary = f"[AKADEMİK DEADLINE] {title}"
            dedup_key = f"{summary}|{dl_date}"
            cal_link = ""
            if dedup_key not in existing_keys:
                cal_link = await asyncio.to_thread(
                    _insert_calendar_event, summary, dl_date, item.get("notes", "")
                )
                existing_keys.add(dedup_key)

            try:
                dl_dt = datetime.fromisoformat(f"{dl_date}T09:00:00").replace(tzinfo=ctx.settings.tz)
                warn_dt = dl_dt - timedelta(days=3)
                if warn_dt <= now_local < dl_dt:
                    warn_dt = now_local + timedelta(minutes=5)
                if warn_dt > now_local:
                    jid = "acad_dl_" + hashlib.sha256(dedup_key.encode()).hexdigest()[:10]
                    ctx.db.upsert_scheduled_job(
                        job_id=jid,
                        name=summary[:80],
                        job_type="reminder",
                        schedule_expr=warn_dt.isoformat(),
                        payload={
                            "message": f"{summary} için son teslim tarihine 3 gün kaldı ({dl_date}).",
                            "send_voice": True,
                        },
                        enabled=True,
                    )
            except Exception as exc:
                logger.warning("Deadline hatırlatma planlanamadı: %s", exc)

            added.append({"summary": summary, "deadline": dl_date, "calendar_link": cal_link})

        if added and ctx.scheduler:
            ctx.scheduler.sync_jobs()

        return {
            "ok": True,
            "mails_scanned": len(mails),
            "deadlines_added": added,
        }

    registry.register(
        ToolDef(
            name="run_weekly_literature_radar",
            description=(
                "PubMed üzerinde vNOTES, robotic gynecology, isthmocele ve placenta accreta spectrum "
                "yayınlarını tarayıp en önemli 3 çalışmayı Türkçe özetler."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "Kaç günlük yayınlar taransın (varsayılan 7)"},
                },
            },
            handler=run_weekly_literature_radar,
            category="academic",
        )
    )

    registry.register(
        ToolDef(
            name="scan_academic_deadlines",
            description=(
                "Gmail'de DergiPark, Editorial Manager, Wiley, Frontiers hakemlik/revizyon maillerini tarar; "
                "Google Takvim'e [AKADEMİK DEADLINE] ekler ve 3 gün kala sesli Telegram uyarısı kurar."
            ),
            parameters={"type": "object", "properties": {}},
            handler=scan_academic_deadlines,
            category="academic",
        )
    )
