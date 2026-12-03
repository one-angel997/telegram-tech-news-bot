import asyncio
import re
from urllib.parse import urlsplit

from telegram import Update

from app.common.config import get_config
from app.common.logging import logger
from app.feeds.fetcher import fetch_feed
from app.feeds.source_registry import (
    get_categories,
    get_category_feed_urls,
    get_feed_urls,
    get_generic_feed_urls,
)
from app.summarizer.llama_client import summarize_text
from app.telegram.keyboards import build_category_keyboard, build_summary_keyboard


NEWS_SEND_DELAY_SECONDS = 1
MAX_NEWS_PER_REQUEST = 10
MAX_ENTRIES_PER_FEED = 5
IMAGE_SUFFIXES = (".avif", ".gif", ".jpeg", ".jpg", ".png", ".webp")


def normalize_title(title: str) -> str:
    return re.sub(r"\\W+", " ", title.casefold()).strip()


def clean_summary(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "")


def is_image_url(url: str) -> bool:
    return urlsplit(url).path.casefold().endswith(IMAGE_SUFFIXES)


def get_entry_link(entry) -> str:
    """Prefer the article's HTML alternate link over feed image/enclosure links."""
    links = entry.get("links", [])
    if isinstance(links, list):
        for candidate in links:
            href = candidate.get("href", "")
            rel = candidate.get("rel", "")
            media_type = candidate.get("type", "").casefold()
            if (
                href
                and rel == "alternate"
                and (not media_type or media_type == "text/html")
                and not is_image_url(href)
            ):
                return href

    link = entry.get("link", "")
    if link and not is_image_url(link):
        return link

    # Some feeds expose the canonical article URL as id/guid instead of link.
    for key in ("id", "guid"):
        candidate = entry.get(key, "")
        if (
            isinstance(candidate, str)
            and candidate.startswith(("http://", "https://"))
            and not is_image_url(candidate)
        ):
            return candidate

    return ""


def matches_category(entry, category_id: str, categories: dict) -> bool:
    if category_id == "all":
        return True

    category = categories.get(category_id, {})
    keywords = category.get("keywords", [])
    text = f"{entry.get('title', '')} {entry.get('summary', '')}".casefold()

    return any(
        re.search(rf"(?<!\\w){re.escape(keyword.casefold())}(?!\\w)", text)
        for keyword in keywords
    )


async def start(update: Update, context):
    config = get_config()
    categories = get_categories()
    if len(categories) == 1:
        category_id = next(iter(categories))
        await list_news(update, context, category_id)
        return

    bot_name = config.get("bot", {}).get("display_name", "News Bot")

    await update.message.reply_text(
        f"Ciao! 👋\\nSono il bot {bot_name}.\\nScegli una categoria:",
        reply_markup=build_category_keyboard(categories),
    )


async def fetch_news(category_id: str = "all"):
    entries = []
    seen = set()
    categories = get_categories()
    generic_urls = set(get_generic_feed_urls())
    specialist_urls = set(get_category_feed_urls(category_id))
    has_single_category = len(categories) == 1

    for feed_url in get_feed_urls(category_id):
        feed = fetch_feed(feed_url)
        for item in feed.entries[:MAX_ENTRIES_PER_FEED]:
            # With one configured category it represents the complete news stream,
            # so do not narrow shared feeds by keywords. With multiple categories,
            # keep classifying articles from shared feeds as before.
            if (
                not has_single_category
                and category_id != "all"
                and feed_url in generic_urls
                and not matches_category(item, category_id, categories)
            ):
                continue

            title = item.get("title") or "Senza titolo"
            link = get_entry_link(item)

            key = normalize_title(title) or link
            if key in seen:
                continue
            seen.add(key)

            content = item.get("summary") or item.get("description") or ""
            if "content" in item:
                try:
                    content = item.content[0].value
                except (AttributeError, IndexError, KeyError, TypeError):
                    pass

            entries.append({
                "title": title,
                "link": link,
                "content": clean_summary(content),
            })

    return entries[:MAX_NEWS_PER_REQUEST]


async def list_news(update, context, category_id: str = "all"):
    categories = get_categories()
    has_single_category = len(categories) == 1
    category_name = (
        "tutte le categorie"
        if category_id == "all" and not has_single_category
        else categories.get(category_id, {}).get("label", "tutte le notizie")
        if category_id != "all"
        else "tutte le notizie"
    )

    await update.effective_message.reply_text(
        f"🔍 Recupero le ultime notizie: {category_name}..."
    )

    entries = await fetch_news(category_id)
    if not entries:
        await update.effective_message.reply_text(
            f"Non ho trovato notizie per {category_name} al momento.",
            reply_markup=(None if has_single_category else build_category_keyboard(categories)),
        )
        return

    context.chat_data["last_news"] = entries

    # Invia una notizia per messaggio, ciascuna con il proprio pulsante riassunto.
    # La pausa riduce il rischio di superare i limiti di invio di Telegram.
    for index, entry in enumerate(entries):
        if index:
            await asyncio.sleep(NEWS_SEND_DELAY_SECONDS)

        text = f"📰 {index + 1}. {entry['title']}"
        if entry["link"]:
            text += f"\\n{entry['link']}"

        await update.effective_message.reply_text(
            text,
            reply_markup=build_summary_keyboard(index),
        )

    if not has_single_category:
        await asyncio.sleep(NEWS_SEND_DELAY_SECONDS)
        await update.effective_message.reply_text(
            "Scegli un'altra categoria per continuare:",
            reply_markup=build_category_keyboard(categories),
        )


async def summary_callback(update: Update, context):
    query = update.callback_query
    await query.answer()

    data = query.data
    try:
        _, idx = data.split(":")
        idx = int(idx)
    except (ValueError, TypeError):
        await query.message.reply_text("Dati non validi.")
        return

    entries = context.chat_data.get("last_news", [])
    if idx < 0 or idx >= len(entries):
        await query.message.reply_text("Notizia non trovata. Riprova a richiedere le notizie.")
        return

    entry = entries[idx]
    await query.message.reply_text(
        f"📝 Sto preparando il riassunto di:\\n{entry['title']}\\nAttendi..."
    )

    try:
        summary = summarize_text(entry.get("content") or entry.get("title"), target_chars=600)
        await query.message.reply_text(
            f"🔖 Riassunto:\\n\\n{summary}\\n\\nLink: {entry['link']}"
        )
    except RuntimeError as exc:
        logger.exception("Errore nel riassunto")
        await query.message.reply_text(f"Non sono riuscito a generare il riassunto: {exc}")
