"""V.E.R.A. <-> INSTA-OTODM Orkestrasyon Araçları (GitHub BILGI_TABANI.txt + Admin Stats)."""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx

from vera.config import Settings
from vera.tools.registry import ToolContext, ToolDef, ToolRegistry

logger = logging.getLogger("vera.tools.insta")


async def fetch_insta_stats_summary(settings: Settings) -> dict[str, Any]:
    """Fetches last-7-day Instagram DM statistics cleanly for tools or morning briefings."""
    base = (settings.insta_bot_url or "").strip().rstrip("/")
    if not base:
        return {"error": "INSTA_BOT_URL tanımlı değil."}
    params = {"key": settings.insta_bot_key} if settings.insta_bot_key else {}
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            resp = await client.get(f"{base}/admin/stats", params=params)
            resp.raise_for_status()
            data = resp.json()
        return {"ok": True, "url": base, "stats": data}
    except Exception as exc:
        return {"error": f"Insta-OtoDM istatistikleri alınamadı: {exc}"}


def register_insta_orchestrator_tools(registry: ToolRegistry) -> None:
    """Registers Instagram clinic bot knowledge & stats orchestration tools."""

    async def update_insta_knowledge(
        ctx: ToolContext,
        instruction: str,
        filename: str = "BILGI_TABANI.txt",
    ) -> dict[str, Any]:
        token = (ctx.settings.github_token or "").strip()
        repo = (ctx.settings.insta_repo or "yusufziyakizildemir/insta-otodm").strip()
        clean_inst = (instruction or "").strip()
        if not token:
            return {"error": "GITHUB_TOKEN ortam değişkeni tanımlı değil."}
        if not clean_inst:
            return {"error": "Güncelleme talimatı boş olamaz."}

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        api_url = f"https://api.github.com/repos/{repo}/contents/{filename.lstrip('/')}"

        try:
            async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
                get_resp = await client.get(api_url)
                current_text = ""
                sha = ""
                if get_resp.status_code == 200:
                    payload = get_resp.json()
                    sha = payload.get("sha", "")
                    raw_b64 = payload.get("content", "")
                    if raw_b64:
                        current_text = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
                elif get_resp.status_code != 404:
                    get_resp.raise_for_status()

                updated_text = ""
                if ctx.llm and ctx.settings.gemini_api_key:
                    prompt = (
                        "Sen bir klinik Instagram DM asistanı bilgi tabanı editörüsün.\n"
                        f"HEDEF DOSYA: {filename}\n"
                        f"KULLANICI DEĞİŞİKLİK TALİMATI: {clean_inst}\n\n"
                        f"MEVCUT İÇERİK:\n{current_text[:10000]}\n\n"
                        "Mevcut yapı ve doğrulanmış bilgileri koruyarak istenen değişikliği uygula. "
                        "Yalnızca güncellenmiş tam dosya metnini döndür, açıklama veya markdown kod bloğu ekleme."
                    )
                    llm_res = await ctx.llm.generate_simple(prompt, use_smart=False)
                    if llm_res.model != "error" and llm_res.text.strip():
                        updated_text = llm_res.text.strip()

                if not updated_text:
                    updated_text = (current_text.rstrip() + f"\n\n[Güncelleme] {clean_inst}\n").lstrip()

                put_body: dict[str, Any] = {
                    "message": f"VERA sesli güncelleme: {clean_inst[:65]}",
                    "content": base64.b64encode(updated_text.encode("utf-8")).decode("ascii"),
                }
                if sha:
                    put_body["sha"] = sha

                put_resp = await client.put(api_url, json=put_body)
                put_resp.raise_for_status()
                commit = put_resp.json().get("commit", {})
                return {
                    "ok": True,
                    "repo": repo,
                    "filename": filename,
                    "commit_sha": commit.get("sha", "")[:12],
                    "commit_url": commit.get("html_url", ""),
                    "preview": updated_text[:400],
                }
        except Exception as exc:
            return {"error": f"Insta bilgi tabanı güncellenemedi: {exc}"}

    async def get_insta_dm_stats(ctx: ToolContext) -> dict[str, Any]:
        return await fetch_insta_stats_summary(ctx.settings)

    registry.register(
        ToolDef(
            name="update_insta_knowledge",
            description=(
                "insta-otodm reposundaki BILGI_TABANI.txt dosyasını GitHub üzerinden güncelleyerek "
                "Instagram DM botunun klinik/muayene bilgilerini otomatik değiştirir."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "instruction": {
                        "type": "string",
                        "description": "Örn: 'Bu Perşembe kongredeyim, sadece Pazartesi muayene var'",
                    },
                    "filename": {
                        "type": "string",
                        "description": "Varsayılan: BILGI_TABANI.txt",
                    },
                },
                "required": ["instruction"],
            },
            handler=update_insta_knowledge,
            category="insta",
        )
    )

    registry.register(
        ToolDef(
            name="get_insta_dm_stats",
            description="Insta-OtoDM botunun son 7 günlük mesaj sayısını ve en sık sorulan konuları çeker.",
            parameters={"type": "object", "properties": {}},
            handler=get_insta_dm_stats,
            category="insta",
        )
    )
