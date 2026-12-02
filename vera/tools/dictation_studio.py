"""Sıfır Yazım Sesli Vaka & Fikir Dikte Motoru (KVKK Anonimleştirme + Google Docs)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from vera.tools.google_workspace import _require_service, is_google_connected
from vera.tools.registry import ToolContext, ToolDef, ToolRegistry

_DOC_PROMPTS: dict[str, str] = {
    "vaka_taslagi": (
        "Dağınık sesli vaka notunu akademik tıbbi vaka takdimi (Olgu Sunumu) taslağına dönüştür: "
        "Başlık, Öz/Giriş, Olgu Sunumu (Yaş/Cinsiyet, Başvuru Şikayeti, Bulgular, Müdahale, Sonuç), Tartışma Noktaları."
    ),
    "reels_senaryosu": (
        "Dağınık fikri kısa tıbbi bilgilendirme Instagram Reels / YouTube Shorts senaryosuna dönüştür: "
        "Dikkat Çekici Hook (0-3 sn), Ana Bilgi Akışı (15-40 sn), Etik/Bilgilendirme Kapanışı (CTA)."
    ),
    "ders_notu": (
        "Sesli notu öğrenciler/asistanlar için düzenli ders/sunum notuna dönüştür: "
        "Ana Başlıklar, Öğrenim Hedefleri, Klinik İpuçları, Özet Maddeler."
    ),
}


def scrub_kvkk_pii(text: str) -> str:
    """Anonymizes Turkish national IDs, phone numbers, emails, and patient-name lines."""
    if not text:
        return ""
    cleaned = re.sub(r"\b[1-9]\d{10}\b", "[TCKN GİZLENDİ]", text)
    cleaned = re.sub(
        r"(?:\+?90|0)?\s*\(?5\d{2}\)?[\s.-]?\d{3}[\s.-]?\d{2}[\s.-]?\d{2}",
        "[TELEFON GİZLENDİ]",
        cleaned,
    )
    cleaned = re.sub(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
        "[EPOSTA GİZLENDİ]",
        cleaned,
    )
    cleaned = re.sub(
        r"(?im)^([ \t\-*]*(?:hasta\s*(?:ad[ıi]\s*(?:soyad[ıi])?|ismi)|ad\s*soyad)\s*[:=]\s*).*$",
        r"\1[ANONİM HASTA]",
        cleaned,
    )
    return cleaned


def register_dictation_studio_tools(registry: ToolRegistry) -> None:
    """Registers voice-to-structured-document dictation engine with KVKK guard."""

    async def create_structured_doc(
        ctx: ToolContext,
        raw_notes: str,
        doc_type: str = "vaka_taslagi",
        title: str = "",
    ) -> dict[str, Any]:
        notes_in = (raw_notes or "").strip()
        if not notes_in:
            return {"error": "Dönüştürülecek ham notlar boş olamaz."}

        dtype = (doc_type or "vaka_taslagi").strip().lower()
        if dtype not in _DOC_PROMPTS:
            dtype = "vaka_taslagi"

        safe_notes = scrub_kvkk_pii(notes_in)
        body_text = safe_notes
        if ctx.llm and ctx.settings.gemini_api_key:
            prompt = (
                f"{_DOC_PROMPTS[dtype]}\n\n"
                "KESİN KVKK KURALI: Çıktıda ASLA gerçek hasta adı, soyadı, T.C. kimlik no, telefon numarası "
                "veya kişisel tanımlayıcı bilgi bulunmasın. Gerekirse '34 yaşında kadın hasta' gibi anonim ifade kullan.\n\n"
                f"HAM SESLİ NOT:\n{safe_notes}"
            )
            llm_res = await ctx.llm.generate_simple(prompt, use_smart=False)
            if llm_res.model != "error" and llm_res.text.strip():
                body_text = llm_res.text.strip()

        final_body = scrub_kvkk_pii(body_text)
        stamp = datetime.now(ctx.settings.tz).strftime("%Y-%m-%d %H:%M")
        doc_title = scrub_kvkk_pii((title or f"VERA {dtype.replace('_', ' ').title()} — {stamp}").strip())

        if is_google_connected(ctx.settings):
            def _save_gdoc() -> dict[str, Any]:
                docs_svc = _require_service(ctx.settings, "docs", "v1")
                doc = docs_svc.documents().create(body={"title": doc_title}).execute()
                doc_id = doc["documentId"]
                docs_svc.documents().batchUpdate(
                    documentId=doc_id,
                    body={"requests": [{"insertText": {"location": {"index": 1}, "text": final_body}}]},
                ).execute()

                folder_note = "Google Drive kök dizinine kaydedildi."
                try:
                    drive_svc = _require_service(ctx.settings, "drive", "v3")
                    found = drive_svc.files().list(
                        q="name = 'VERA_Notlar' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
                        fields="files(id)",
                    ).execute().get("files", [])
                    if found:
                        folder_id = found[0]["id"]
                    else:
                        folder = drive_svc.files().create(
                            body={"name": "VERA_Notlar", "mimeType": "application/vnd.google-apps.folder"},
                            fields="id",
                        ).execute()
                        folder_id = folder["id"]
                    meta = drive_svc.files().get(fileId=doc_id, fields="parents").execute()
                    prev_parents = ",".join(meta.get("parents", []))
                    drive_svc.files().update(
                        fileId=doc_id,
                        addParents=folder_id,
                        removeParents=prev_parents,
                        fields="id, parents",
                    ).execute()
                    folder_note = "Google Drive / VERA_Notlar klasörüne taşındı."
                except Exception:
                    pass

                return {
                    "ok": True,
                    "doc_type": dtype,
                    "title": doc_title,
                    "document_id": doc_id,
                    "url": f"https://docs.google.com/document/d/{doc_id}/edit",
                    "kvkk_scrubbed": True,
                    "location": folder_note,
                    "preview": final_body[:450],
                }

            try:
                return await asyncio.to_thread(_save_gdoc)
            except Exception as exc:
                # Fallback cleanly to local workspace markdown if Google API fails
                local_err = str(exc)
        else:
            local_err = "Google Workspace bağlı değil."

        docs_dir: Path = ctx.settings.data_dir / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", doc_title)[:50].strip("_") or "vera_doc"
        out_path = docs_dir / f"{safe_slug}.md"
        out_path.write_text(f"# {doc_title}\n\n{final_body}\n", encoding="utf-8")
        return {
            "ok": True,
            "doc_type": dtype,
            "title": doc_title,
            "local_path": str(out_path),
            "kvkk_scrubbed": True,
            "note": f"Yerel olarak kaydedildi ({local_err})",
            "preview": final_body[:450],
        }

    registry.register(
        ToolDef(
            name="create_structured_doc",
            description=(
                "Dağınık sesli vaka/fikir/ders notunu KVKK uyumlu biçimde anonimleştirerek "
                "vaka_taslagi, reels_senaryosu veya ders_notu formatında Google Docs'a kaydeder."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "raw_notes": {"type": "string", "description": "Sesli not veya ham fikir metni"},
                    "doc_type": {
                        "type": "string",
                        "enum": ["vaka_taslagi", "reels_senaryosu", "ders_notu"],
                        "description": "Çıktı şablon türü",
                    },
                    "title": {"type": "string", "description": "İsteğe bağlı belge başlığı"},
                },
                "required": ["raw_notes"],
            },
            handler=create_structured_doc,
            category="productivity",
        )
    )
