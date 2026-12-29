# Calendly connector (source)

**Status: experimental.** It passes the contract tests against fixtures. It has not been
confirmed against a real Calendly account. Change the status only after a real run.

## What it does

It reads the bookings made in Calendly and follows each one like a form fill: did the person
who booked become a contact, get an owner, and get a reply?

The clock starts when the booking was **made**, not when the meeting takes place. Calendly
can list events only by the time the meeting starts, so the connector lists every event that
starts after the beginning of the period, however far ahead, reads the invitees of each one,
and keeps those who booked inside the period.

## What it supports and what it does not

| Feature | Supported |
|---|---|
| Read the bookings of the token's own user | Yes |
| Read the bookings of the whole organization | Yes, with `CALENDLY_SCOPE=organization` and the token of an admin or owner |
| Group events, with one request per invitee | Yes |
| The invitee's name and answers, used when a missing contact is created | Yes. An answer fills a contact field only when the question is named like it, such as `company`. |
| Retry on a rate limit, waiting as long as Calendly says | Yes |
| Choose which event types count | No. Every booking counts, so use a user whose bookings are demo requests. |
| Guests an invitee adds to a meeting | No. Only the person who booked is followed. |
| Writing anything | No. A source never writes. |

### Cancelled and rescheduled bookings

- **A cancelled booking still counts,** whoever cancelled it. The person asked for a demo, so
  they should be a contact, and the count for a day does not change afterwards.
- **A rescheduled booking counts once, from the first booking.** Calendly makes a new invitee
  and links the two with `old_invitee` and `new_invitee`. The connector skips an invitee that
  has an `old_invitee`: the first one stays on the list as cancelled and holds the time the
  person asked. If the first booking was made before the period, the request is not in the
  period.

## What it promises

See [docs/promises.md](../promises.md).

| Part | Value |
|---|---|
| Promise type | `form_to_contact` |
| What goes in | A person books a meeting. |
| What should come out | A contact exists for that email in the connected CRM. |
| Window | 15 minutes (`form_to_contact_minutes`) |
| How each side is counted | In: invitees by their `created_at`; the id is the email address, lower case. Out: contacts the CRM created in the period. |
| Fuzzy, with a minimum rate | No |
| What "not kept" looks like | A booking older than the window with no contact, or a day of bookings and no new contacts at all. |
| What it cannot show | Bookings the token cannot see. With a user's token, one that was first made with a colleague and then moved to this user is not counted. |

Source, read on 29 December 2026:
[List Events](https://developer.calendly.com/api-docs/calendly-api/scheduled-events/list-scheduled-events),
[List Event Invitees](https://developer.calendly.com/api-docs/calendly-api/scheduled-events/list-event-invitees),
[Get current user](https://developer.calendly.com/api-docs/calendly-api/users/get-current-user),
[Handling invitee reschedules](https://developer.calendly.com/docs/webhooks/handling-reschedules) and
[Rate Limits](https://developer.calendly.com/api-docs/overview/rate-limits).

## Permissions it needs

| Use | Permission |
|---|---|
| Reading events and invitees | `scheduled_events:read` |
| Finding out whose token it is | `users:read` |
| Writing | None. A source never writes. |

A normal user's token sees only that user's bookings. Reading the whole organization needs the
token of an admin or owner. Source, read on 29 December 2026:
[Authorization Scopes](https://developer.calendly.com/docs/authentication/scopes).

## Settings

| Variable | What it is |
|---|---|
| `CALENDLY_API_TOKEN` | A [personal access token](https://developer.calendly.com/docs/authentication/how-to-authenticate-with-personal-access-tokens) with the two scopes above |
| `CALENDLY_SCOPE` | Optional: `user` (default) or `organization` |

Switch it on with `sources: [calendly]` in `rules.yaml`.

## How many requests it makes

One for the user, one per 100 events, and one or more for each event that can hold a booking of
the period. A one-to-one event booked before the period is not opened. Calendly allows 50
requests a minute on the free plan and 500 on a paid one. When it answers HTTP 429, the
connector waits as long as `X-RateLimit-Reset` says and tries again, up to four times. A
look-back audit over many bookings can therefore take several minutes on the free plan.

## Try it on a test account, never on production

1. Create a test account with Calendly and book a few meetings with made-up names.
2. Put its token in `.env` as `CALENDLY_API_TOKEN`.
3. Run `dexraflow run --dry-run` and compare the report with the bookings in Calendly.

## Checked

- [x] `dexraflow connector check calendly` passes (11 of 11, 29 December 2026)
- [ ] A real run on a test account worked, on (date), by (who)
