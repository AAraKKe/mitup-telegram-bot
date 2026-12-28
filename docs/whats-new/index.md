---
description: "What each Mitup release brings, newest first: a short summary of what you will notice, with the complete list of changes folded underneath."
icon: material/new-box
---

# What's new

Every release of Mitup gets a section here, newest first. Each one opens with what you will notice in the bot, and the complete list of changes is folded underneath. The longer stories live on the [Blog](../blog/index.md).

<!-- releases -->

## v3.1.1

_28 December 2026_

The boring kind of release. Every so often we update the software Mitup is built on, and there is nothing here you'd notice. Go argue about where to eat instead.

??? note "Full changelog"

    **Fixed**

    - Sharing a location over the sea when setting your timezone asks you to try again instead of showing an error. ([!829](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/829))

    **Under the hood**

    - Dependencies are updated: boto3 to 1.44.19, boto3-stubs to 1.44.19, deepdiff to 9.2.1, fastapi to 0.165.2, sqlalchemy to 2.1.10, typer to 0.29.3, uvicorn to 0.56.0, zensical to 0.1.5. ([!826](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/826))
    - The copy button on code blocks in the documentation has no grey box around it, and punctuation, comments and built-in words are light enough to read. ([!826](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/826))
    - Dependencies are updated: cryptography to 51.0.1, ty to 1.4.0. ([!827](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/827))
    - The lock file is refreshed with the latest compatible dependency versions. ([!828](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/828), [!833](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/833))
    - Dependencies are updated: boto3 to 1.45.0, boto3-stubs to 1.44.23, deepdiff to 9.3.0, fastapi to 0.168.1, psycopg to 3.3.10, pytest-xdist to 3.9.0, pyyaml to 6.0.5, uvicorn to 0.57.0, zensical to 0.1.6. ([!830](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/830))
    - Dependencies are updated: python to 3.14.11. ([!831](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/831))
    - Dependencies are updated: boto3 to 1.45.5, boto3-stubs to 1.45.5, debugpy to 1.8.23, fastapi to 0.168.4, sqlmodel to 0.0.51, ty to 1.5.0, typer to 0.29.5, uvicorn to 0.58.0, zensical to 0.1.7. ([!832](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/832))

## v3.1.0

_13 December 2026_

This release fixes several small issues around [inviting people](../user-guide/sharing_and_joining.md#inviting-a-guest). You would not guess it from looking at the bot, but adding a friend to a meeting got better from start to finish.

- Tap *😄 Invite*{.button-like} in a group and your chat with Mitup opens straight away, and if you're new, setup waits until you've added your guest.
- [Meeting cards](../user-guide/sharing_and_joining.md#the-shared-card) shared in your chats show the new guest and headcount as soon as you confirm.
- Confirming twice, retyping a misspelt name or going back to an earlier screen no longer loses the invite or adds the wrong person.

??? note "Full changelog"

    **Changed**

    - When you add a guest to a meeting you have not joined, the bot confirms the invitation and says whether your guest is on the guest list or the waiting list, instead of leaving you a copy of the meeting card. ([!809](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/809))
    - The main menu ends on a line of its own with the version of Mitup you are using and a small What's new link, away from the buttons. ([!824](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/824))

    **Fixed**

    - A single failed connection to Telegram no longer shows you an error: the bot tries the request again before giving up. ([!797](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/797))
    - Linking Patreon no longer shows an error page when the browser opens the return page from Patreon twice. ([!808](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/808))
    - Someone who never opened the bot can tap Invite on a meeting shared in a group: the bot opens, takes the guest's name first and offers the setup afterwards. ([!810](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/810))
    - While you are inviting a guest in the bot chat, Join, Leave and the other buttons on meeting cards keep working instead of showing an error. ([!810](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/810))
    - Meeting cards shared in chats show a guest added by name, and the new participant count, as soon as the invitation is confirmed. ([!812](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/812))
    - Buttons stop loading right away when the meeting they belong to is gone or you no longer have an account. ([!813](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/813))
    - When the bot cannot message you in private, pressing a button tells you why and what to do, instead of loading forever. ([!814](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/814))
    - Adding a guest by name copes with the unexpected: pressing Confirm twice, going back to an older screen, retyping the name or opening an expired link no longer loses the invite or adds the wrong person. ([!815](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/815))
    - Tapping a button while the bot is slow or restarting no longer shows "Oops! Something unexpected happened" when nothing went wrong. ([!816](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/816))
    - When something goes wrong while you set up Mitup or open a link, you now get one clear message instead of two that contradict each other, and your next message is no longer taken as the answer to something you had left open. ([!817](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/817))
    - Pressing a button twice by accident, such as Cancel while you edit a meeting, no longer replaces the result with "You've already answered this question". ([!822](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/822))
    - While the database is down, the bot now says that something went wrong and keeps what you were doing open, so you can try again. Before, it did not answer at all in your own chat with it. ([!823](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/823))

    **Under the hood**

    - Dependencies are updated: python to 3.14.10. ([!744](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/744))
    - Dependencies are updated: tornado to 6.6.1. ([!791](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/791))
    - Dependencies are updated: click to 8.5.1, fastapi to 0.165.0, psycopg to 3.3.9, pydantic to 2.14.4, pytest-asyncio to 1.5.0, pyyaml to 6.0.4, sqlalchemy to 2.1.9, sqlmodel to 0.0.50, ty to 0.0.107. ([!795](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/795))
    - The lock file is refreshed with the latest compatible dependency versions. ([!796](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/796))
    - The database connection leak metric counts only connections held outside a transaction, so overlapping updates no longer read as leaks. ([!798](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/798))
    - Dependencies are updated: babel to 2.19.0, ty to 0.0.115, uvicorn to 0.55.0. ([!799](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/799))
    - Dependencies are updated: uv to 0.13.9. ([!800](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/800))
    - Dependencies are updated: renovatebot/pre-commit-hooks to 44.258.2. ([!801](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/801))
    - Dependencies are updated: renovatebot/pre-commit-hooks to 44.259.0. ([!802](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/802))
    - Dependency scanning uses GitLab's SBOM-based analyzer, which checks `uv.lock` for known vulnerabilities. ([!803](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/803))
    - Every workspace member pins the single Python minor the images ship (`==3.14.*`), and Renovate bumps that pin, ruff's target version and `uv.lock` in the same merge request as the images. Renovate holds httpx below 0.29 until python-telegram-bot allows it. ([!804](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/804))
    - Every direct Python dependency is pinned to an exact version, so each bump comes through the grouped dependency merge request with its release notes. ([!805](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/805))
    - Every merge request compares the rendered docs site with its base and posts the differences as a comment, so a dependency update that changes the site shows up in review. ([!806](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/806))
    - The hourly scheduled pipeline scans dependencies again, so merge requests compare their licenses with the default branch instead of listing every license as new. ([!807](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/807))
    - Merge requests from forks can pass the pipeline: it runs entirely in the fork, with the fork's own CI image. ([!818](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/818))
    - The bot no longer sends Telegram a second answer to a button tap it has already answered. ([!819](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/819))
    - The alarm Lambda image uses the boto3 that its AWS base image ships instead of installing a second copy, and the build fails if a copy is bundled again. ([!820](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/820))
    - The bot and events images carry only the Babel locale data the supported languages need, which makes each image about 10 MB smaller to download. The image build fails if a supported language cannot format a date. ([!821](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/821))

## v3.0.0

_15 November 2026_

From this release on, you can keep up with what changes in each version of Mitup.

- The [main menu](../user-guide/main_menu.md#account) shows the version of Mitup you are using, with *What's new*{.button-like} beside it, which opens this page.
- Links in a meeting's title or description can be tapped on the [meeting card](../user-guide/create_a_meeting.md#the-meeting-card).

??? note "Full changelog"

    **New**

    - The main menu shows the version of Mitup you are using, with a What's new link beside it that opens the list of what each release brings. ([!785](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/785))

    **Changed**

    - Links in meeting titles and descriptions are kept. Pasted addresses, links behind text and email addresses can be tapped on the meeting card. ([!778](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/778))
    - When a meeting cannot be shared, the share panel says it is not a shareable meeting instead of showing up empty. ([!781](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/781))
    - The website's news posts live on a blog at /blog/, old /news/ links lead to the same post there, and a new What's new page lists what each release brings. ([!784](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/784))

    **Fixed**

    - When something goes wrong after a tap on a meeting card in a group, only the person who tapped sees the error, as a pop-up. An inline search that hits an error returns empty results instead of loading forever. ([!777](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/777))
    - The cards of a meeting show it as deleted however the meeting was deleted, including the automatic cleanup, deleting all past meetings, and the deletion of its owner's account. ([!779](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/779))
    - When someone deletes their account, they leave the meetings they had joined: the meeting cards update and the next person on the waiting list gets the place. ([!782](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/782))
    - The supporting Mitup and limits pages say what the Brewer tier adds: the same caps as a free account, plus photos on your meeting cards. ([!792](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/792))

    **Under the hood**

    - The daylight saving test for the one-week end limit uses Beirut, whose clock rules are stable across timezone database versions. ([!780](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/780))
    - Every merge request records its change in a changelog fragment under changelog.d/, checked by CI, and towncrier compiles the fragments into CHANGELOG.md. ([!783](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/783))
    - A release is prepared in a merge request that compiles the changelog and adds the version to the What's new page, and is then tagged with mb release. ([!786](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/786))
    - Renovate and the Crowdin sync write their own changelog fragments, the changelog check requires them, and preparing a release fills in their merge request number. ([!787](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/787))
    - Tapping the note on a refused share opens the main menu, and a share query with a number too large to be a meeting id is refused like any other instead of raising a fault. ([!788](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/788))
    - The release skill asks for a shorter summary written for users: a word limit per release size, one sentence per point, and fixes only when people were running into them. ([!793](https://gitlab.com/meetupbot/mitup-telegram-bot/-/merge_requests/793))

Releases before v3.0.0 are listed on the [GitLab releases page](https://gitlab.com/meetupbot/mitup-telegram-bot/-/releases).
