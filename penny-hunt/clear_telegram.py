#!/usr/bin/env python3
"""Delete every old message in the Penny Hunt Telegram group, so only new updates show.

Bots can't read chat history, so this sends one silent message to learn the newest
message id, then deletes ids from there back to 1, 100 at a time. The tabs (topics)
stay: their creation messages can't be deleted, and deleting what's in a tab
doesn't remove the tab. The bot has to be a group admin allowed to delete messages.

Usage:
    python3 clear_telegram.py --yes
"""
import argparse
import json
import sys
from pathlib import Path

from telegram_api import Bot, TelegramError

HERE = Path(__file__).resolve().parent


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--yes", action="store_true", help="really delete (it can't be undone)")
    args = ap.parse_args()
    tg = json.loads(Path(args.config).read_text(encoding="utf-8")).get("telegram") or {}
    if not tg.get("chat_id"):
        sys.exit("clear_telegram: no telegram.chat_id in config.json")
    if not args.yes:
        sys.exit("clear_telegram: this deletes every message in the group. Run it again with --yes.")

    bot = Bot(chat_id=str(tg["chat_id"]))
    me = bot.call("getMe")
    member = bot.call("getChatMember", {"chat_id": bot.chat_id, "user_id": me["id"]})
    if member.get("status") != "creator" and not member.get("can_delete_messages"):
        sys.exit("clear_telegram: the bot isn't allowed to delete messages in this group. "
                 "Make it an admin with 'Delete messages' turned on.")

    newest = bot.send_message("🧹", silent=True)["message_id"]
    keep = {int(t) for v in (tg.get("topics") or {}).values() for t in (v.values() if isinstance(v, dict) else [v])}
    ids = [i for i in range(newest, 0, -1) if i not in keep]
    failed = []
    for start in range(0, len(ids), 100):
        batch = ids[start:start + 100]
        try:
            bot.call("deleteMessages", {"chat_id": bot.chat_id, "message_ids": batch})
        except TelegramError:
            # One message in the batch can't go (a service message, say): do these one at a time.
            for i in batch:
                try:
                    bot.call("deleteMessage", {"chat_id": bot.chat_id, "message_id": i})
                except TelegramError as e:
                    if "not found" not in str(e):
                        failed.append((i, str(e)))
    print(f"clear_telegram: cleared message ids 1–{newest} (kept the tab starts {sorted(keep)})", file=sys.stderr)
    if failed:
        print(f"clear_telegram: {len(failed)} couldn't be deleted, e.g. {failed[:3]}", file=sys.stderr)


if __name__ == "__main__":
    main()
