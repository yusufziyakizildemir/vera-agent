"""VERA Şuna Bak — Görselden Otomatik Fiş/Fatura Harcama ve Etkinlik Takvim Aksiyonu."""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from vera.tools.google_workspace import is_google_connected
from vera.tools.registry import ToolContext, ToolDef, ToolRegistry

if TYPE_CHECKING:
    from vera.agent import VeraAgent


def _parse_json_obj(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?|```$", "", (raw or "").strip(), flags=re.MULTILINE).strip()
    match = re.search(r"\{[\s\S]*\}", cleaned)
    if not match:
        return {}
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


async def auto_process_image(
    agent: VeraAgent,
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    user_hint: str = "",
    session_id: str = "vision",
    channel: str = "telegram",
) -> dict[str, Any]:
    """Classifies an image via Gemini Vision and executes receipt expense or calendar event actions."""
    prompt = (
        "Bu görseli incele ve yalnızca tek bir JSON nesnesi döndür:\n"
        "{\n"
        '  "kind": "receipt" | "event" | "general",\n'
        '  "amount": 0,\n'
        '  "currency": "TRY",\n'
        '  "category": "yemek/market/ulaşım/fatura/sağlık/genel",\n'
        '  "merchant": "firma adı",\n'
        '  "title": "etkinlik veya belge başlığı",\n'
        '  "start_iso": "YYYY-MM-DDTHH:MM:SS",\n'
        '  "end_iso": "YYYY-MM-DDTHH:MM:SS",\n'
        '  "location": "konum",\n'
        '  "summary": "Türkçe kısa ve net analiz/özet"\n'
        "}\n"
        "- Fiş veya fatura ise kind='receipt' yap, toplam tutarı ve kategoriyi yaz.\n"
        "- Kongre programı, uçuş bileti, davetiye veya takvim etkinliği ise kind='event' yap.\n"
        "- Diğer görsellerde (tıbbi görüntü, belge, nesne vb.) kind='general' yap ve summary doldur."
    )
    if user_hint:
        prompt += f"\nKullanıcı notu: {user_hint}"

    resp = await agent.llm.chat(
        system_prompt="Sen VERA'nın hassas görsel sınıflandırma ve veri çıkarım modülüsün.",
        messages=[{"role": "user", "content": prompt}],
        tools_gemini=None,
        tools_openai=None,
        use_smart=False,
        attachments=[{"bytes": image_bytes, "mime_type": mime_type}],
    )
    data = _parse_json_obj(resp.text)
    kind = str(data.get("kind") or "general").strip().lower()
    ctx = agent.make_tool_context(session_id=session_id, channel=channel)

    if kind == "receipt":
        try:
            amount = float(data.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        if amount > 0:
            currency = str(data.get("currency") or "TRY").upper()[:6]
            category = str(data.get("category") or "genel").lower()[:40]
            note = str(data.get("merchant") or data.get("summary") or "Fiş/Fatura").strip()[:120]
            exp_res = await agent.registry.execute(
                "manage_expenses",
                {
                    "action": "add",
                    "amount": amount,
                    "currency": currency,
                    "category": category,
                    "note": note,
                },
                ctx,
            )
            return {
                "kind": "receipt",
                "action_taken": exp_res,
                "reply": f"{amount:g} {currency} [{category}] harcaması kaydedildi ({note}).",
                "tools_used": ["manage_expenses"],
            }

    if kind == "event":
        title = str(data.get("title") or "").strip()
        start_iso = str(data.get("start_iso") or "").strip()
        if title and start_iso and is_google_connected(agent.settings):
            end_iso = str(data.get("end_iso") or "").strip()
            if not end_iso:
                try:
                    dt = datetime.fromisoformat(start_iso)
                    end_iso = (dt + timedelta(hours=1)).isoformat()
                except Exception:
                    end_iso = start_iso
            cal_res = await agent.registry.execute(
                "calendar_create_event",
                {
                    "summary": title,
                    "start_iso": start_iso,
                    "end_iso": end_iso,
                    "location": str(data.get("location") or ""),
                    "description": str(data.get("summary") or ""),
                },
                ctx,
            )
            return {
                "kind": "event",
                "action_taken": cal_res,
                "reply": f"'{title}' etkinliği {start_iso} tarihine Google Takvim'e eklendi.",
                "tools_used": ["calendar_create_event"],
            }

    summary = str(data.get("summary") or resp.text or "Görsel incelendi.").strip()
    return {"kind": kind, "action_taken": None, "reply": summary, "tools_used": []}


def register_vision_action_tools(registry: ToolRegistry) -> None:
    """Registers automated receipt/event visual action tool."""

    async def analyze_and_act_on_image(
        ctx: ToolContext,
        image_bytes_b64: str = "",
        mime_type: str = "image/jpeg",
        user_hint: str = "",
    ) -> dict[str, Any]:
        if not image_bytes_b64.strip():
            return {"error": "Base64 görsel verisi ('image_bytes_b64') gerekli."}
        if not ctx.llm or not ctx.settings.gemini_api_key:
            return {"error": "Görsel analiz için GEMINI_API_KEY gerekli."}
        raw = base64.b64decode(image_bytes_b64)
        # Re-use LLM directly when invoked standalone inside tool registry
        prompt = (
            "Görseli incele; fiş/fatura ise tutar/para birimi/kategori çıkar, "
            "bilet/kongre davetiyesi ise etkinlik/tarih/konum çıkar, aksi halde tıbbi/genel analiz yap."
        )
        if user_hint:
            prompt += f" Not: {user_hint}"
        res = await ctx.llm.chat(
            system_prompt="Sen VERA'nın görsel analiz uzmanısın.",
            messages=[{"role": "user", "content": prompt}],
            attachments=[{"bytes": raw, "mime_type": mime_type}],
        )
        return {"ok": True, "analysis": res.text}

    registry.register(
        ToolDef(
            name="analyze_and_act_on_image",
            description=(
                "Gönderilen fiş/fatura, uçuş bileti, kongre programı veya tıbbi görseli analiz edip "
                "harcamaya veya takvime işler."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "image_bytes_b64": {"type": "string", "description": "Base64 görsel içeriği"},
                    "mime_type": {"type": "string", "description": "MIME türü (varsayılan image/jpeg)"},
                    "user_hint": {"type": "string", "description": "İsteğe bağlı kullanıcı açıklaması"},
                },
                "required": ["image_bytes_b64"],
            },
            handler=analyze_and_act_on_image,
            category="vision",
        )
    )
