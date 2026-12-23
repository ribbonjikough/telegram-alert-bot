# Plan: multi-user pipelines

Status: not enabled. The bot is single-owner on purpose (`ALLOWED_USER_ID`). This note records how the concurrent
pipeline design can grow into several users later, so that step needs no rewrite.

## Where things stand

- One pipeline per destination (`target_chat_id`), all running at the same time (`bot/src/checker.py`).
- Inside a pipeline the destination's subscriptions run one after another, so a chat's posts stay in order.
- Feeds are shared per cycle by `(site, key)`: one fetch and one media preparation, however many destinations
  subscribe. Each destination keeps its own memory of what it already received (`posted_tweets`).
- The database already stores `owner_user_id` on `destinations` and `subscriptions`, and the uniqueness of a
  destination is `(owner_user_id, target_chat_id)`.

## What changes for several users

1. **Pipeline key.** Group pipelines by `(owner_user_id, target_chat_id)` instead of `target_chat_id`. Today the two are
   the same thing because there is one owner. A chat that two users both registered would then get two pipelines.
   Decide first whether that is wanted (two subscription lists posting into one chat) or whether a chat belongs to the
   first user who registered it. The second is simpler and avoids duplicate posts.
2. **Subscription uniqueness.** `subscriptions` is unique on `(target_chat_id, source, twitter_username)`. Add
   `owner_user_id` to that key only if the same chat may be configured by several users.
3. **Deduplication memory.** `posted_tweets` is keyed by `(target_chat_id, source, tweet_id)`. It stays correct as long
   as a chat has one owner. With shared chats it needs the owner in the key.
4. **Access control.** Replace the single `ALLOWED_USER_ID` comparison in `handlers.guard` by a lookup in an allow
   list (a table or an environment list). Every command already works on `update.effective_user.id`, so handlers
   mostly need the guard changed and nothing else.
5. **Selected destination.** `context.user_data["dest"]` is per Telegram user already, so each user keeps their own
   selection.
6. **Owner notifications.** `Notifier` sends to one owner. Errors that belong to one user's destination should go to
   that user (the pipeline knows its `owner_user_id`). Errors that belong to the whole bot (login problems of the
   shared X account, an invalid token) keep going to the bot admin.
7. **Fairness and limits.** Per-site semaphores (X tabs, Danbooru requests) are global and stay global, which is what
   protects the sites. Add a cap on subscriptions per user, because every feed costs shared capacity.
8. **Credentials.** The X cookies and the Danbooru key are the bot admin's and are shared by all users. Say so in the
   documentation before enabling other users, because their feeds are fetched with those accounts.

## Order of work

1. Add `owner_user_id` to the pipeline key and the in-memory structures, with tests using two fake owners.
2. Decide the shared-chat rule (item 1) and adjust the two unique keys with a migration like the `source` one in
   `bot/src/db.py`.
3. Replace the guard by an allow list and add an admin-only command to manage it.
4. Route notifications per owner.
5. Add the per-user subscription cap.
