# Learnings

Running notes from driving site2cli API-first against real sites and fixing what broke.
Newest entries at the bottom of each section. Tracking issue: #52.

## Method

- **API-first, no LLM in the loop.** `discover` turns a page's traffic into actions; the calling
  agent (Claude Code) then drives `site2cli run`. On WebArena-Verified shop-admin this answered
  31 of 32 attempted retrieval tasks from one discovered endpoint. That is not a benchmark score:
  the 32 were picked because that endpoint could answer them.
- **Second scorer run, with table actions.** 25 more retrieval tasks were answered from
  server-rendered pages through `discover --table` and `run --har`; the official scorer passed 24.
  Together with the first run that is 55 of 57 attempted, out of 86 retrieval tasks (182 tasks on
  the site). Still not a benchmark score: 29 retrieval tasks and all 96 mutate/navigate tasks are
  unattempted, and which page and filter to use was planned by the calling agent. The HAR files
  were the ones `run --har` recorded, not hand-built as in the first run.
- **Navigate tasks, attempted API-first.** A navigate task is scored on the last request in the
  trace. Ten report tasks were each answered with one GET through a table action; the official
  scorer passed 7. The first run scored 0 of 10 for one reason (see "ask for what you expect").
  Two failures expect a `report_type` field those reports' own filter forms do not have; one is
  the reading of "this year". Not attempted: orders-by-status, theme pages, and the customer list
  (no table on the page, so no action could be registered).
- **Measure before migrating.** Issue #14 asked whether to drop Playwright for raw CDP. Measured:
  a `discover` took 16.05 s, of which 15.00 s was a fixed wait and 0.31 s browser overhead; raw
  CDP would save about 0.15 s. The answer was "keep Playwright, remove the fixed wait" (#104).
  The claim in the issue ("capture is ~80% of the time") was true and pointed at the wrong cause.
- **Read-only run of the remaining tasks: 4 of 13.** Retrieval 4 of 5; navigate 0 of 8, because
  the data was reachable only as JSON grid calls and the scorer counts an HTML page request as
  a navigation. Running totals on shop-admin, no LLM: retrieval 59 of 62 attempted (86 on the
  site), navigate 7 of 18, change-data 0 of 78 attempted. The run named two missing
  capabilities, both since built: page actions (#112) and read-only form actions (#113).
- **Re-score with page and form actions: 21 of 28.** Navigate 3 of 8 (customer list and theme
  pages pass as page actions; the five orders-by-status tasks still fail because this site keeps
  the filter in a bookmark saved by POST, so no page URL expresses it). Retrieve 18 of 20 (review
  ratings read from the edit form). Running totals on shop-admin, no LLM: retrieval 77 of 82
  attempted (86 on the site), navigate 10 of 18, change-data 0 of 78 attempted.
- **A benchmark finds bugs unit tests do not.** Every bug below was invisible to 620 passing tests
  because the fixtures were friendlier than a real server (lower-case headers, dotted hostnames,
  JSON regardless of `Accept`, honest status codes).
- **Reproduce on the real site, then pin it with a local server.** Each fix has a test that fails
  with the source change stashed. A test that was never seen failing proves nothing.

## What real servers do that fixtures did not

| Assumption in the code | What the real site did | Fix |
|---|---|---|
| Response header is `content-type` | HTTP/1.1 keeps `Content-Type`; only HTTP/2 lower-cases | #53 |
| Cookie domain matches request host | stdlib cookie jar treats `localhost` as `localhost.local` | #53 |
| An API endpoint returns JSON | Same URL serves a page or data depending on `Accept` | #53 |
| `--json` output is JSON | Rich wrapped long lines and ate `[...]` as markup | #53 |
| Discovery sees every parameter | It sees one page load; filters and sort were never recorded | #54 |
| HTTP 200 means it worked | Logged-out calls return 200 with `{"ajaxExpired": 1}` | #55 |
| An endpoint's method can be found by its description | Without an LLM pass there is no description; the generated client was never used | #57 |
| Python-safe names are fine on the wire | `paging[pageSize]` was sent as `paging_pagesize` | #57 |
| A hostname identifies a site | Two apps on one host, different ports, shared one registry row, spec and client | #60 |
| Re-discovering a site refreshes it | It replaced parameters, spec and client with one page's view and reset the stats | #61 |
| Every page's data arrives as JSON | Reviews, search terms, reports and order lines are server-rendered tables with no data request at all | #65 |
| A table cell belongs to one row | The best-seller report's period cell uses `rowspan`; every later row came back shifted one column | #70 |
| A response's body is there when its headers are | A 233 KB grid response was sometimes not readable yet; the body was dropped and the endpoint stored with no shape | #92 |
| An API is a set of URLs | GraphQL is one `POST /graphql` with many operations; they collapsed into one unusable action | #90 |
| Only numbers and UUIDs are path parameters | `/repos/psf/requests` and `/breed/hound/images` are data too; each became its own literal action | #95 |
| Every response ends | An event stream never finishes loading; a call to one would hang | #97 |
| One page shows what a site can do | Each admin grid is its own page; one run now loads several in one browser session | #64 |

## Design rules that came out of it

- **Never drop input silently.** An argument the tool does not recognise is forwarded (safe
  methods) or rejected before dispatch (writes). A plausible, successful, wrong answer is the
  worst outcome for an agent, because it cannot tell.
- **A caller error is not evidence about the action.** It must not bump failure counters and
  must not fall through to another tier that would act on the same arguments.
- **Success needs evidence, not just a status code.** Compare the response's top-level shape with
  what discovery recorded before promoting a transport to `http_verified`.
- **Fix both paths.** The generated-client path and the raw HTTP path drifted twice (Accept
  header, shape check). When changing one, test both — parametrise the test over the two.
- **Features collide where they meet, not where they are written.** Five branches built in
  parallel were each correct alone. The bugs appeared on merging: HAR export wrote a `--header`
  secret in clear text (neither branch knew of the other), and re-discovery merged a port-80
  discovery into another port's site once bare hosts could resolve fuzzily. Re-run the suite and
  re-read the seams after every merge, not just the diff of each branch.
- **A fuzzy lookup is for reads.** `get_site("localhost")` resolving to the only site on that
  host is friendly; a write through the same alias silently touched nothing, and a merge through
  it touched the wrong site. Writes need the exact stored key.
- **A credential is a credential whatever it is named.** Name-based redaction (`auth`, `token`,
  `cookie`) missed `X-M2-Admin-Auto-Login`. Anything the user passed as a secret is redacted by
  provenance, not by pattern.
- **Say what was not done.** A PR that says "Closes #N" closes the issue even when half of its
  "Done when" is untouched; #51 was reopened for the workflow/browser part.
- **Heuristics that pick "the biggest" are unstable.** The largest table on a page is the data
  table until the result is empty, when a layout table wins. Table actions remember the column
  names seen at discovery and prefer a table that shares them. Ids are no better: Magento's
  best-seller table id is random per request.
- **An empty result and a login page must not look alike.** A table action with no matching
  table on a 200 page is `unexpected_response`, or `auth_required` when it is a login page —
  never a successful empty list.
- **A secret configured once needs a narrower blast radius than one typed now.** `--header` goes
  to every host the page contacts and says so. A header stored with `auth header set` is easy to
  forget, so it is sent only to its exact host and port, and dropped on a redirect that leaves it.
- **Redirects carry secrets too.** A `Location: /home?token=...` put the token into the HAR's
  response header and `redirectURL` even though request URLs were redacted. Redact every place a
  URL is written, not just the request line.
- **Forwarding unknown arguments pays off twice.** Because safe-method calls pass unrecorded
  arguments through (#41), a table action accepted Magento's grid controls with no extra code:
  `limit=200`, `page=2`, and `filter=<base64 of "detail=disappointed">` for a full-text review
  search that the truncated grid text could not answer.
- **A wrong-shaped success is still the worst outcome.** The rowspan bug returned
  `{"Interval": "Cruise Dual Analog Watch", "Product": "$55.00"}` with `outcome: success`. It was
  caught by reading rows, not by any check. Shape checks compare key names, not whether a price
  sits in the price column.
- **Rank by what makes data data, then by size.** `--table auto` now prefers a table with named
  header columns over a header-less label/value table, and lists the tables it did not pick so
  the choice is visible and correctable.
- **A path template must be filled or refused.** An unsubstituted `{order_id}` used to be sent
  literally. A missing path argument, one containing `/` or `\`, or one equal to `.` or `..`, is
  now rejected before dispatch, and accepted values are percent-encoded — an argument must not be
  able to change which endpoint is called.
- **Retries need a budget the caller can see.** A rate-limited read is re-sent at most 3 times
  within 5 seconds of waiting; a server asking for longer gets no early retry — the result comes
  back as `rate_limited` with the parsed wait, attempts made and why it stopped. Writes are never
  re-sent. The budget is per call, not shared across concurrent runs.
- **Merging hides drift.** Because re-discovery keeps the first run's types and response shape,
  a diff of "known" against "merged" shows nothing. The re-discovery diff compares against the
  raw capture, and reports endpoints not seen this run as information, not as removals.
- **Ask for what you expect — every time.** The JSON fix (#53) taught "send `Accept:
  application/json` to a JSON endpoint". Table actions then shipped fetching HTML with
  `Accept: */*`. A scorer that recognises a page navigation by its Accept header turned that into
  0 of 10; fixing the tool (#82) made it 7 of 10 without touching an answer.
- **A list that stops early must say so.** `--all-pages` reports pages, items, whether the walk
  is complete and why it stopped. It stops on an empty page, a repeated page (a server ignoring
  the page parameter), a reported total, or a bound — and a truncated walk is never `complete`.
- **Count what the data supports.** `stats` reports attempts, not runs (a fallback counts twice)
  and "successes without an LLM", not a dollar saving. It stores site, action, tier, outcome and
  timing — no argument values or URLs. An unregistered site's "action" is the caller's free text,
  so it is stored as `(unregistered)`.
- **Classify from data, not from your own messages.** The breaking-change check searched the
  diff's description for "missing keys"; a response key with that name was flagged as a removal.
  The change record now carries the removed keys.
- **A check with no evidence passes everything.** The logged-out check (#55) compares a response
  with the shape discovery recorded. When discovery recorded none, the check silently had nothing
  to compare, and both `run` and a generated test accepted a logged-out stub. Found only because
  a generated test passed *without* credentials — always run the negative case on the real site.
- **Safety is a property of the operation, not of the HTTP verb.** A GraphQL query is a read
  sent with POST and a mutation is a write on the same URL. Retry, tier fallback and argument
  forwarding now ask one helper (`is_replay_safe`) instead of looking at the method.
- **A mutation's error does not prove nothing happened.** An errors-only GraphQL response can
  follow a partly executed mutation, so it is marked for review and never retried on another tier.
- **Generated tests must be safe to run blind.** The generated file sends nothing unless opted
  in, never calls a write, carries no credential, and skips a call it has no example argument for
  rather than inventing one.
- **Similar shape is not evidence of sameness.** The first path-parameter rule merged paths
  whose responses looked alike, and collapsed `/api/users`, `/api/teams`, `/api/roles` into one
  action behind a uniform envelope (or three empty lists). The rule that works asks for positive
  evidence that a segment is data: the response repeats the path value (`"name": "requests"`,
  an image URL containing `hound`). No body or an empty list is no evidence, so no merge.
  Under-merging is the status quo; over-merging silently loses actions.
- **Probe a heuristic with the case that should NOT fire.** The over-merge was found by feeding
  it three sibling resources, not by its own tests, which only checked different shapes.
- **An endless response needs bounds and an honest end.** A stream read stops at an event or
  time limit and says `complete: false` unless the server closed it; it is never buffered for a
  trace, and never retried once it has delivered events.
- **Pagination must not trust the server's next pointer.** A next URL on another origin is
  never requested (stored credentials would follow it); a next-URL query key cannot overwrite a
  path argument; a page identical to any earlier page stops the walk before it is appended.
- **A mock of a third-party attribute hides its removal.** `page.accessibility` no longer exists
  in Playwright 1.58; the call raised, every caller swallowed it, and the tests mocked the call,
  so the accessibility tree had been dead for every user on a current install. Mock one layer
  lower and keep one real-browser test per integration (#103).
- **Research an emerging standard before building on it.** The WebMCP issue named an API
  (`navigator.modelContext`) that has since been removed, and proposed treating a page tool as a
  direct-API action, which the spec rules out: a tool is a callback of one live document. Only
  listing was built, marked not runnable (#99).
- **Role and name are not an identity.** Two "Save" buttons share both; an indexed action now
  resolves the exact node it was read from.
- **Record what happened, not what was attempted.** The first step cache appended a key press
  before sending it and a wait whether or not its condition was met, so a saved workflow could
  contain an action the accepted run never performed — possibly a write. A step is recorded only
  after it succeeded; a navigation that raised makes the whole run uncacheable.
- **A replay has no judge.** Replaying saved steps re-performs clicks with no model looking at
  the page, so a run that may write is not saved without an explicit opt-in, a POST stays a write
  even when the action's endpoint is a GET, and a replay ending on a login page is not a success.
- **Scrub at the end, not at the moment.** The interactive mode scrubbed a typed password from
  captured requests when the step ran; a slow request captured later kept it, and so did the
  URLs of filtered-out requests kept as examples in the capture statistics. A secret is removed
  once, after the capture has finished, from everything that will be written or printed.
- **Check that the data is in the page before building the reader.** Review ratings looked
  unreachable; fetching the real edit page first showed five radio inputs with one checked, so a
  form reader could work. All five labels are "★", so the rating comes from the checked input's
  id (`Rating_4`), not its label — only the real page could show that.
- **A CSRF token is on the login form too.** Using it as evidence that "the expected form is
  here" would let a login page pass; secret-named fields are excluded from the evidence as well
  as from the output.
- **A form submission is its own action, confirmed on every run.** `discover --form-submit`
  registers it (never `--form`); `run --submit` sends it. The page is read first each run, so
  the form key is fresh and the target comes from the page; the form is sent once, never
  retried, and no other tier is tried after a failure, because a browser "finishing the job"
  would be a second, unconfirmed write. A 200 is not success: the landing page is read, and a
  login page or an error element fails the run with `requires_review`. A password-type field is
  only identifiable from the markup, so the HAR recorder is told its name before the request.
- **Errors must say why.** A bad API key surfaced as "did not reach the goal"; "No API traffic
  captured" appeared on a page making 20+ XHR calls.
- **A local server that holds the user's login is a new way in, so it starts closed (#9).**
  `serve` listens on 127.0.0.1 only, wants a per-run bearer token, checks the `Host` header
  (a rebinding page reaches loopback but cannot fake it), sends no CORS header and refuses
  writes unless started with `--allow-writes`. It also parts from the first rule above: an
  unknown argument of a read is rejected, not forwarded, because the caller is a program rather
  than the user at a prompt. Stored credential values are removed from every response, since a
  "who am I" endpoint echoes the headers it was sent.
- **A parameter nobody passes is not a feature.** `fetch_and_convert` always accepted cookies;
  `scrape` never passed the stored ones, so it returned the sign-in page with a 200 (#45). It
  now sends the host's scoped jar, drops it when a redirect leaves the host:port, and exits 1
  with a warning when the fetched page has a password field. The stored jar is still per host,
  so a direct scrape of another port on the same host gets the same cookies; `extract` and
  `search --scrape` use the same fetch and still send none. Review then found two holes:
  an https to http redirect keeps the same site key, so the scope check now also refuses a
  downgrade; and a regex over the source flagged a password field quoted in a comment or
  script, so the page is parsed and only a real `<input type=password>` counts.
- **After a write, absence of an error is not evidence (#123).** The first real submits (a
  Magento admin) were wrong both ways. The session cookie came with `Domain=localhost`, which
  Python's cookie jar refuses (no dot), so the POST went without it, was answered 302 to the
  dashboard, saved nothing and was called success; and a save that worked was called failed
  because of a static `_error` tooltip that only a stylesheet hides. Now: cookies a site sets
  for its own host name are carried from the read to the submit, to the exact host:port only;
  a redirect to a page that is neither the form's page nor its target needs a visible
  success element, or the run is `unexpected_response` with `requires_review`; hidden ancestors
  hide their error elements; and an error element the form page already showed word for word
  is passed over only beside a success element. The write is still sent once.
- **A form built by script is replayed from the request, not from the page (#122).** Static
  HTML cannot give the fields, options or button a script adds, so `discover --interactive`
  keeps the urlencoded POST a step made and offers it as a write action. Stored: page and
  target paths, field names, and the values of fields that are neither secret nor held by the
  page as a hidden input. A hidden input's value (form key, CSRF token) is read from a fresh
  page on every run, on the same client, so its cookie goes with it. Ids stay literal after one
  capture; the same step on a second record in the same session turns every differing path
  segment and number in a field name into an argument (the same pair of values is the same
  argument). Limits: only a navigating POST (not fetch/XHR), no file upload, no typed password,
  a token kept only in a script variable or `<meta>` is not found, a page with a password input
  is taken for a login page, and a per-session key in the URL path is stored as captured.
  The first run on a real Magento admin showed three things the fixture had not. (1) Its CMS
  page and product save forms post `multipart/form-data` with text fields only, so "multipart
  means upload" refused the forms that mattered most: a multipart body of text parts is now
  kept and sent as multipart; only a file part is refused (an empty file input still posts
  one). (2) One page has several writes (Save Review, Delete Review); naming the action after
  the page made the second silently replace the first. Actions are named after the POST's
  target path, and replacing one whose target differs asks first. (3) Capturing a delete or
  cancel performs it, and with one capture the id is literal, so the action could only repeat
  the step on a record that no longer existed while the server still answered success. The
  registration now says so and names the literal ids, and a path id of a single capture is an
  optional argument defaulting to the captured id.
  A second run on that admin, and a review, showed what that override had opened.
  (4) **A captured value is one record's content.** Pointing a single capture at another
  record sent review 1's nickname, title and text into review 2. Run on another id, no
  captured value is sent: each field takes what that record's own page holds, an argument
  wins, and a field the page does not hold stops the run by name before anything is sent.
  (5) **Equal values are not a binding.** The note claimed `status_id` "holds the URL's id"
  because both were 1. With one capture nothing is inferred from equality; with two, a
  field that follows the id is bound to it and is no longer an argument of its own.
  (6) **A field the page holds is never an argument,** whatever its name (`__VIEWSTATE`
  matches no secret pattern): it is re-read, and redacted in a HAR. A hidden name the page
  holds with two values, a repeated per-session field, and a repeated field that varies
  between captures are refused at registration rather than guessed; a hidden default and its
  ticked checkbox keep one source each.
  (7) **The site key is not an origin.** It drops the scheme, so a form captured on https
  could be replayed from a relative path on an http base URL with the stored credentials. A
  capture is registered only on the scheme the site is registered with.
  (8) A write action is kept out of the OpenAPI `paths` and the generated clients (listed
  under `x-form-submit-actions`): a plain POST there would skip the page read and `--submit`.
  A prompt is printed raw by a terminal, so anything in it is masked first. A multipart body
  built by the HTTP client is a stream the HAR hook cannot read; it is built here instead.
  (9) **"Two values on the page" is not ambiguity when the form is known.** The refusal in
  (6) broke the real Save Review capture: its form holds `stores[]` twice, and another form
  holds it too. When exactly one form in the HTML posts to the captured target, only its
  hidden inputs count, and a name it repeats is re-read occurrence by occurrence, in order.
  The page-wide rule (and its refusal) is left for a form that is not in the HTML, and a
  different number of occurrences than was captured is refused. A rule written for the
  script-built case must be checked against the static case it also runs on.
  (10) A HAR's `postData.text` is what consumers read: for a multipart body it is rebuilt
  from the redacted parts with the same boundary, beside `params`.
  These fixes were tested on the local fixture; they have not been re-run on that admin.
- **A control the list filters out must not be the only handle on its children (#127).**
  Chromium reports `<select multiple>` (and `role=listbox`) as `listbox`, not `combobox`. Only
  its options had an index, and the interactive list leaves options out, so Websites and
  Customer Groups were invisible and unselectable. The listbox is now indexed and listed with
  its options (`*` marks the chosen ones); `select N A,B` chooses exactly those (a native
  select through `select_option`, a `role=listbox` by clicking the options whose state must
  change). A step that selects several options is not saved to a workflow.
- **"0 API calls" meant "no response that looks like an API", not "nothing was sent" (#127).**
  A form sent by fetch/XHR was skipped twice: the form hook kept only navigating POSTs, and the
  capture keeps a response by its content type or path, so a POST that answers an HTML fragment
  on a path with no `/api/` in it was dropped as `non_api`. The request is the evidence, so the
  hook now keeps a urlencoded or text-only multipart POST sent by fetch/XHR during a click the
  user confirmed as a write, and offers it under the rules of #122 (it is sent with
  `X-Requested-With` at run time only when the page sent it). A POST outside a confirmed click
  and one with a JSON body are named and not offered. Once registered, the same POST is removed
  from the captured exchanges: when it answers JSON it would otherwise also be written to the
  spec as a plain endpoint with no `--submit`. After-submit evidence gets a JSON branch: a 2xx
  JSON object with a truthy `error`, a non-empty `errors` or `success: false` is `failed` (to
  review); a JSON object without one is success; anything else follows the HTML rule. Fixture
  only: that the real admin's Submit Comment answers an HTML fragment was not re-checked there.
- **A replayed request is a snapshot: of one record, of one moment, of one browser (#126).**
  A 16-task write pass on the same admin wrote wrong data three ways. (1) The guard of (4)
  watched the id in the URL path only. A CMS save carries its id in a body field (`page_id`),
  which was a plain argument: `page_id=5` posted page 3's captured content to page 5. A body
  field whose captured value is the page URL's id, and that is named `id` or like the path
  segment before that id (`/page_id/3/`), now names the record together with the path id:
  giving either reads that record's page, and its fields come from there or the run stops
  before sending. Equality alone is still no binding (5); the name is the second witness.
  (2) The browser posts `product[price]=''` for a control a configurable product shows
  disabled; replaying that blanked the parent price. A field the caller did not pass now
  takes the value the fresh page's form holds; if the page does not hold it, the captured
  value is sent only when non-empty, and an empty one is left out and listed in
  `omitted_fields`. An enabled empty control is held by the page, so it is still sent empty:
  a required field is not dropped silently. The cost: on a form that is in the HTML, a
  captured edit is no longer repeated unless passed as an argument.
  (3) The #123 rule compared error text with the form's page, but an order address save
  lands on the order page, whose static "This tab contains invalid data" tooltip the form's
  page never had. When a redirect ends on a page with error elements, that page is fetched
  once more by GET (never a write): error text that is there on any visit, or that the page
  repeats in hidden or template content, is passed over, and only beside a success element.
  A flash error is shown once, so it is not in the second GET and still fails the run.
  Not done: a save the server accepts with an empty required price is still a success here;
  an error a page shows on every visit beside a success message is taken for static.
  Review of that fix found four ways the new evidence could itself be wrong, each reproduced
  first. "The form sharing the most field names" let a search form stand in for a
  script-built save form, so fresh values are read only from the one form that posts to the
  captured target (as hidden fields already were), else nothing is known. A repeated name
  took fresh values one by one and fell back to captured ones when they ran out (captured
  A,B; now C; sent C,B): the form's values for a name now go as one group. The second GET's
  body was used whatever its status, so an error page repeating the text made a real error
  look static: only a 200 counts. Hidden text was matched by substring ("Required field
  help" hid "Required"): whole messages only. Reading more from the page means every new
  source needs the same question the first one got: is this the form, the page, the message?
  Tested on the local fixture only.
- One click can send two form POSTs, and the first may not be the write (#127). A product
  Save on the shop admin posts the form by XHR to `/validate/` and then navigates with the
  real POST to `/save/`; both were offered at `done`, validate first, so one `y` registered
  the check and lost the save. Rule: within one confirmed step, a fetch/XHR POST whose field
  names all appear in a later POST to another path is a pre-check: said once, not offered.
  A navigating POST is offered before an XHR one. The step line now counts form POSTs
  ("caused 0 API call(s) and 1 form POST") instead of contradicting the line under it, and
  counts an API call when its response arrives: CI once said 0 because the page navigated
  before the body read finished within the wait (not reproduced locally; shown with a stand-in).
  Not done: a pre-check that answers JSON is still a captured API call, so it is still
  registered as a plain POST action; a site that really saves twice (XHR, then the same
  fields elsewhere) loses the first offer. Tested on a local fixture only.
- "The same step" was decided by the field names, and a script-built form has no fixed set of
  them (#127). Saving three products in one session registered only the last: captures were
  grouped by page, target and the exact list of field names, each product posts its own list,
  so each was a step of its own; all three got the same templated path, and the later one
  replaced the earlier without a word. A field an earlier capture had posted and the last one
  had not was lost with it (the admin's "unknown argument" turned out to have another cause,
  below). Now a step is its page and
  target (ids set aside); fields are lined up by name (numbers set aside) and occurrence over
  any number of captures. A value that differs is a required argument with no value kept; a
  field not every capture posted is an optional argument, sent only when passed; registration
  names both lists. Cost: a product form captured on several records needs every differing
  field (name, SKU, price) passed on each run, and a name posted several times with differing
  values still refuses the merge. Registration also notes a field the step posted empty when
  a value is known for it: from an earlier capture of the same record, or from the page's own
  HTML form. The page is read after the step ran, so for a script-built form captured once
  nothing is known and nothing is said. Reasoned from the code and shown on a local fixture
  with real Chromium before the admin was re-run.
  The run on the admin afterwards: the merge works, and it is safe but impractical. Merging
  three simple products gave id + 10 required + 84 optional arguments, and changing one field
  on a product that was not captured was refused for 9 missing required arguments. A merged
  action cannot yet do a one-field edit on another record; reading a record's current values
  from a script-built form is an open design question, not decided here. Three more findings.
  (1) The validate XHR of a configurable product was offered again: it carries a few fields
  the save does not, and the pre-check rule wanted every name. It now wants 90 percent of the
  check's names in the later POST (`PRECHECK_OVERLAP`); a form sharing fewer is still offered.
  (2) A browser does not post a field it holds unchanged in script data, so a single capture
  never carried the quantity and it is rightly no argument; the refusal now says so and says
  that capturing the step once with that field edited makes it one. (3) The cleared-field note
  did not appear for the configurable product, and will not: its prior price lives in script
  data. The note covers only static inputs of the page's own form and earlier captures of the
  same record in the session; site-specific script data is not parsed.
  (4) A rule applied per step inherits the step's timing: on the slower configurable product
  the save navigated after the step's wait had ended, so the step held only the validate POST
  and the pre-check rule never saw the two together. Each form POST now carries the count of
  confirmed clicks it followed; the rule runs over the session's posts (same page, same
  confirmed click) at every report, at `done` after one more look, and before the offers.
  Fixture only; a save sent after `done` is typed is still not captured.
  Review of the merge found that lining fields up by name opened cases the positional zip
  never had: a name only a later capture posts must be reserved before parameters are named
  (a path and a body parameter both became `p_id`), and a repeated name posted more often in
  one capture lost an occurrence nobody could pass (now refused). The rule for a field not
  every capture posted, stated once: no captured value is kept; it is sent when passed, or
  with the value the record's own page form holds (a browser would post that), else left
  out. A refusal that explains itself must tell "never posted" from "posted but not yours
  to give" (a page-held key, a field bound to the id, a repeated name).
- A number inside a field name can be a record's own id, and a single capture cannot know it
  (#127). A "new shipment" form captured on order 298 posts `shipment[items][1561]` and
  `[1563]`, the order's line-item ids; on order 299 the run was refused for those names, though
  299's page holds the same family under its own numbers. Now, when a single capture runs on
  another record and a captured name of the shape `prefix[digits]suffix` is absent from that
  record's freshly read form while the form holds names differing only in that number, the
  captured name is dropped and the record's own fields are sent with their own current values;
  the result lists them in `record_fields`. One of the record's own names may be passed to set
  its value. A captured number is never sent to another record, even when passed; a number
  that is no field of the record is refused, and when the fresh form holds no member of the
  family the old refusal stands. Limits: the family is read only from a form in the page's
  HTML that posts to the target (a script-built form still refuses); only a whole bracketed
  number counts; all of the record's members are sent, as a browser would post them, so
  shipping one line item of several means passing 0 for the others. Local fixture only, not
  re-run on the admin.
  The first try on the admin never reached that rule: registration failed with "the form's
  page could not be read over HTTP (Unfollowed redirect (HTTP 302))". Registration read the
  form's page after the step, and the step had shipped the order: a fully shipped order no
  longer serves its new-shipment form. A step that can run once destroys the evidence its own
  registration needs. Now the page is read over HTTP (one GET, as a run reads it, at most
  10 s) just before every click confirmed as a possible write, and kept with the form POST;
  registration prefers that copy for deciding page-held hidden fields (it is what the
  submitted form held) and falls back on it when the read afterwards fails. The read
  afterwards is still made: a login page there still refuses. With neither read, the old
  refusal. Not the browser's DOM: a run sees only what HTTP returns. Cost: one extra GET of
  the page per confirmed click. Fixture with real Chromium; not yet re-run on the admin.
  Review then asked which numbers are a record's. Not "the last segment": a credit memo
  posts `creditmemo[items][1561][qty]`. The rule: the family is swapped only when the
  record's form holds none of the captured numbers of that family. If it holds one
  (`tracking[1]` held, `tracking[2]` not), the numbers are rows the page counts alike on
  every record, and the missing row is refused as before. A value given for a captured name
  is never moved to another name; the record's own row gets a value only when the caller
  names that row, else its own current value. What remains a guess: a record whose form
  holds only `tracking[3]` gets that row sent with its own value in place of captured rows
  1 and 2, and `record_fields` says so.
- A switch is a checkbox nobody can click (#127). The admin draws "Active" as a checkbox that
  is clipped or moved off-screen, with a styled label on top; the accessibility tree lists the
  checkbox, and a click on it waits until it times out: the label intercepts the pointer, or
  the box "is outside of the viewport" and cannot be scrolled in (both read from Playwright's
  call log on a fixture). The click now does what a person does: for a checkbox or radio that
  cannot be clicked within 2 s, its label is clicked; only with no clickable label is the
  input's own click run from script. No other element gets either. The step says which was
  done and whether the state changed, and such a step is not saved as a replayable workflow.
  A switch built without any input (a div with a click handler) was never affected. Fixture
  with real Chromium only.
  A timeout does not mean "not clicked": Playwright's click also waits for a navigation the
  click starts, so a switch whose change handler navigates slowly timed out after it had
  been toggled, and the next fallback then hung on the leaving page (a second click would
  have switched it back). These clicks now return once dispatched (`no_wait_after`), the
  state is read with a short bound after any timeout, and a changed or unreadable state ends
  the step with what is known instead of another try.
- A rule that protects a record has nothing to protect on a create form (#133). Since #128 a
  field captured empty that the fresh page does not hold is left out, so an edit cannot blank
  a value. On a "new cart price rule" form built by script that dropped ten fields the server
  requires: HTTP 500, empty body, nothing created, and no word about why. The omission now
  applies only when the step's page or target URL names a record: an id in the path (a
  parameter, or the literal id of a single capture) or a numeric query value. With none, the
  empty fields go as captured. And a 5xx (or an unexpected response) after fields were left
  out now names them and says to pass `name=`.
  Review found the hole in that: "no id in the URL" is not "no record". `/account/edit`
  knows its record from the session, and the first rule would have sent its empties and
  blanked stored values. Absence of evidence is the wrong side to act on when the act is a
  write. The rule is now positive: the empties are sent only when the form's page path has
  a segment that is exactly `new`, `create` or `add` (`/sales_rule/promo_quote/new/`);
  everything else omits, as since #128. A create form under another word keeps the omission
  and gets the hint, which now says how a create form is recognised, offers `name=` only
  for fields that take an argument, and says a repeated name needs a new capture. The
  create rule was confirmed on the admin before the review; the narrowed rule on fixtures.
- Not every field lives in a form (#133). An order's comment block is inputs and a select
  in a div, posted by XHR; the fresh-page read, scoped since #128 to the one form posting to
  the target, found nothing, and another order was refused for `history[status]`. Now, for a
  step sent with X-Requested-With that no form of the page posts, and only when run on
  another record, the captured names are looked up among the controls outside every form
  element, by exact name. A name those controls hold with different values stays refused,
  and another form's field of the same name is never read. On the captured record the
  captured values remain the defaults, as before. A bare `fetch()` without the header is
  not covered (the stored flag is the header). Fixture only.
  Review: "held with different values" was first filtered out, which made it look absent,
  and an absent numbered name is swapped for the record's sibling. Unclear and absent are
  now kept apart: an unclear name, or an unclear sibling, is refused. And a control outside
  a form that names its owner (`form="id"`) is that form's, not a loose one.
- "During a confirmed click" was wider than the click (#133). The watch stays on until the
  page is quiet, so when the click navigated, the XHR form POSTs the next page sent while
  loading were kept as posts of the click and offered as write actions. A fetch/XHR POST is
  now kept only when the document that sent it is the one that was clicked on (fragment
  aside); otherwise it is named and not offered. Whether this is how the configurations
  wizard's loading call got offered on the admin is not known: a button that opens a wizard
  is itself confirmed as a possible write, and a POST it sends from the same page cannot be
  told from a save. So an offer made only of fetch/XHR posts now says it "may only load
  data: register it only if this step saved something".
  The first version compared addresses, so a save sent after `pushState` lost its offer:
  an address is not a document. What marks a new document is the request for one: the
  step now notes a main-frame navigation request, and only fetch/XHR posts after it are
  refused. pushState requests nothing. Fixture with real Chromium.
- A fill is focus, select, insert; a page can get in between (#133). The product page copies
  the name into the SKU until the SKU is edited. Written on focus or on the first input,
  that copy drops the selection, and the typed text lands after it: "site2cli capture
  b2site2cli-capture-b2", reproduced exactly on a fixture with both kinds of script. `fill`
  now reads the value back; when it differs, select-all and insert once more, then say what
  the box holds if it still differs (a field that upper-cases its input is reported, not
  fought; a secret's value is not shown). Fixture with real Chromium.
  A fix made where the bug was seen is half a fix when a second path does the same job: a
  saved workflow replayed the fill plainly. Both now call one function; the replayed step
  says `differs` when the box ends up holding something else. The LLM-driven tier's fills
  are unchanged.
- SQLite's busy timeout does not cover the switch to WAL (#133). Python's default timeout
  was already 5 s, yet eight processes opening a fresh registry failed in about one round in
  five, always on `PRAGMA journal_mode=WAL`: SQLite answers "locked" at once there. The
  pragma is now retried for up to 30 s (once another process has switched, it needs no lock),
  the connection's timeout is 30 s, and the migration swallows only "duplicate column", no
  longer every OperationalError (a lock there used to pass silently). Test: 25 rounds of
  eight processes; without the fix it fails almost always, not always.
- A menu is often not a menu to the accessibility tree (#133). After a click on a grid's
  "Actions", `find Update` said "(no elements)". The list was read again after the step, and
  `menuitem`, `menuitemcheckbox`, `menuitemradio` and `tab` were already listed: the items
  were bare `<span>`s with a click handler, which the tree shows as text. The tree does not
  say an element has a handler (Chromium un-ignores a `<span>` that has one and shows a
  `<div>` either way), so the listeners are asked from the debugger, for role-less elements
  that were not in the document's first read only. They are listed as `clickable "text"`.
  Not covered: a handler delegated to an ancestor, a menu hidden by opacity or position,
  and anything there at page load. Separately, `find` searched the list as read after the
  step, so a control a script drew later was found only after `list`; `find` now reads the
  page again and says when the numbers changed. A scripted session that types a number with
  no pause can still be ahead of the page: `list` or `find` first.
- An accessible name is not an identity (#133). A bulk "Update attributes" page listed 42
  checkboxes as `checkbox "Change"`, and the inputs they enable not at all, because disabled
  controls were left out. Elements that share a role and a name now get a hint in the list,
  from one DOM call each: the control's `name`, else its id unless it looks generated (the
  rule of saved-workflow selectors), else the text of the nearest label, legend, heading or
  row header before it in its row or fieldset; `find` matches the hint. A disabled form
  control is listed in page order as `(disabled)`, so a page with one numbers its later
  elements one higher than before; a step on it is refused with the row's one enabled
  checkbox named as the likely enabler (one disabled through `aria-disabled` alone is not
  named, and the refusal stands when the lookup fails). A control's own label is a hint
  when an `aria-label` keeps it out of the accessible name. Numbers are not stable across
  a step: on the real page a dropdown went from [105] to [103] once its box was ticked,
  because the page changed other elements too (which ones was not established; on a local
  page a select keeps its number when enabled). After a step, `find` again. Unique names and pages without disabled controls
  list as before, and the `[@N]` indexes and saved selectors are not touched. Not covered:
  a label laid out after the control, a column header, an enabler that is a select or a
  button, and disabled buttons and links (still unlisted). Checked on a local fixture
  only; the real page's markup was not read again.
- Capturing a Save is a write even when nothing was edited (#133). A browser sends a
  textarea's LF as CRLF, so an unedited Save rewrote 69 line endings of a CMS page. The
  form's page is already read over HTTP before each confirmed click; registration now
  compares each of its fields with what the step posted and says which differ: line endings
  only, another value (both shown, cut at 40 characters), or posted empty where a value was
  held (one note with the earlier cleared-field one). Hidden inputs and secret-named fields
  are not compared. A form built by script has no values in the HTML: the note says the
  comparison could not be made. It never blocks registration.

- **A fix is not finished until the real site has said so, and "the browser's form" is not "what the page posts" (#135, closed unmerged).**
  An opt-in `run --read-with-browser` passed every fixture test: it opened the record's page
  headlessly, read `new FormData(form)` without submitting, and used that as the record's current
  values. On the real admin it changed nothing that mattered: a one-field edit on an uncaptured
  product was refused for 94 missing fields without the flag and 81 with it, because the page keeps
  most of a record in a script data model and renders only some controls into the DOM. The fixture
  had been written from my idea of a script-built form, not from that page. The read itself was
  safe (no write, `updated_at` unchanged) and cost about 2 s. A read that would work has to take
  the body the page itself builds for its save, stopped before it leaves the browser; that is a
  different design and was not started. Review of the closed PR also found holes in its
  read-only policy (scheme downgrade, popup redirects, WebSockets), which is a second reason not
  to keep a half-useful browser path around.

- **For a script-built form, the recorded-workflow tier is what edits one field on another record, not the HTTP tier (#138).**
  On the shop admin a hand-edited workflow (open the record, fill one box, click Save) changed
  only the price of products 237, 872 and 418 and only the title of CMS page 5, in 3 to 5 s
  each, with no LLM: the page itself builds the 96-field body, which is exactly what the HTTP
  form action could not do for an uncaptured record (#135). The file `discover --interactive`
  saved could not do it, for four reasons, each now fixed at save or run time:
  - *Selector.* The fill was saved as `#F0O998T`, an id the page makes up on every load. A
    unique `name` now comes before an id (`input[name="product[price]"]`), and an id counts as
    generated when it has 4+ digits in a row, or an upper-case letter and a digit and no
    `-_:.` separator. It is a guess from one read: a lower-case generated id still passes.
  - *Arguments.* The typed value and the record id were literals and `parameters` was empty,
    so `run ... id=872 price=51.00` ignored both and opened product 237. A typed value is now
    an argument named after its field (`product[price]` -> `price`), an id segment of a
    navigated path one named after the word before it (`/edit/id/237/` -> `id`, the naming
    captured form actions use). An argument the
    steps have no slot for, or a slot with no value, is refused before a browser opens, and
    the result carries `arguments`: the record and values used.
  - *False success.* With those fixed by hand every step "succeeded" in 3.4 s and the price was
    unchanged: Save validates by fetch first and posts the form afterwards, and the replay
    returned when the network went quiet in between. The session already knows which form
    POST a confirmed click caused, so it is stored with the step (`expect`: `POST
    /.../save/id/{id}/.../set/{}/back/edit`; `{}` is an id that differs per record, here the
    attribute set) and the replay waits up to 15 s for that request and its answer. Without
    it the step and the run fail with `requires_review`, and nothing else is tried. "The
    network is idle" is not evidence that a write was sent.
  - *Write rule.* The workflow was marked "may write" and a plain `run` replayed it. It now
    needs `run --submit`, like a captured form action; the MCP server, `serve`, pipelines and
    `--session` have no way to give that, so there it is refused.

  Run on the real admin afterwards, the saved file worked unedited for text fields:
  `set_price id=N price=P --submit` changed only the price on three products (3.5 to 3.8 s),
  a CMS page's title was changed with its content byte-identical, a price the page rejects
  was reported failed after the 15 s wait, and both refusals fired before a browser opened.
  That run also found a wrong-data hazard the fixtures had not: a default is a silent
  argument. `set_price id=872 --submit` wrote the recording's 62.10 to product 872, because
  the session's values had been saved as defaults. For a workflow that may write every
  argument is now required and the session's value is only shown as an example in the
  refusal; a workflow that only reads keeps its defaults. A convenience that is harmless
  for a read is a wrong write for a write. Also from that run: a successful replay now
  says what its success rests on (`outcome`, `submitted`, and `evidence` naming the save
  request that was answered; the value is not read back), `final_page` is the page the
  save landed on, and a switch is saved as the state it was left in (`check`, a true/false
  argument found by the checkbox's `name`), so a replay on a record already in that state
  does not flip it; before, a session that toggled a switch was not saved at all.

  Review then found what "the session knows which request the click caused" had assumed.
  A request was credited to the last confirmed click of the session; it is now credited to
  the last confirmed click made in the document that sent it, and a page that leaves on a
  timer after the step was reported is still credited (the navigation request is watched,
  not the address after the step). When an earlier confirmed click on the same page showed
  no effect of its own, nothing on the page says which of the two sent a later request (a
  script may send it seconds after its click), so the person is asked and "no" saves
  nothing; a native form submit is not asked about. Refusing every such session outright
  would have refused "open a section, then Save", which is how most fields are reached. A
  16+ hex-digit segment in an expected path (a form key) is a wildcard like any id the run
  was not given; a name used only in `expect` is an argument; an empty string is a value,
  as a default and as an argument; an unmet `expect` fails the run whatever the step's own
  flag says. The refusal for a missing `--submit` no longer says `invalid_arguments`, for
  form actions and workflows alike: `confirmation_required` is its label.

  Not covered: a save sent as JSON or with a file upload gets no `expect` (said at save
  time); ids in a query string and `select` values stay literal; steps remembered from an
  LLM-driven run keep their own rules; the switch step, the required-argument rule and the
  review fixes were checked on local fixtures only, not on the real site.

- **A value edited during the capture is not a default of the action** (#127). The same
  hazard as the workflow default, in the captured form action: a session on product 237
  toggled its status and saved; later `run ... "product[price]=62.10" --submit` on that
  product also disabled it, because on a form built by script an unpassed field is sent
  with the captured POST's value, and that POST held the session's edit. A captured POST
  mixes two kinds of value, the record's and the session's, and only the first is a
  default. At registration the fields the session's own `fill`, `select` and switch steps
  set (matched to posted names by the control's `name`), and fields the page as read
  before the step holds statically with another value than was posted, are marked: each
  is a required argument with no stored value (the captured value appears only in the
  registration note). The note lists them; a run without one is refused by name. Every
  run result of a captured action now has `captured_values_sent`: the fields sent with
  the capture's value rather than a passed or page value, also for actions registered
  before (which have no marks and run as they did). With merged captures a field edited
  in any capture is required; a field only some captures posted stays optional, since no
  value was kept for it anyway. A marked field with a number in brackets still gives way
  to the other record's own fields when the action is run on another record.

  Not covered: an edit through a control with no name (a switch drawn as a div) cannot be
  matched to a field; registration says which steps it could not attribute and the value
  stays a captured one. An edited multi-select cannot be an argument, so its edit stays
  captured too, and is said; it is recognised by the control's name followed by `[]` or
  `[<index>]` in the posted names (`website_ids` posts `website_ids[]`), or by a name
  posted more than once. On a static form a value the page's own script rewrote before
  the save counts as an edit.

  The real-site run confirmed the rule (a status toggle is refused when only the price is
  passed; an unedited capture needs nothing extra) and found three faults in the note, all
  of the same kind: a sentence written for one case printed in another. A checkbox click
  is confirmed like any click that may write, so the matched switch was also listed as a
  click the session "could not tell" about; "differed between the captures" was printed
  for an edited field after one capture; and an edited multi-select was reported as a
  control no posted field is named like. A note that contradicts itself is read as a
  fault of the action, so each sentence now has one condition and a test that it is
  absent otherwise.

  Review found three ways an edit escaped its mark. An edit is noted before its step runs,
  not after: a switch that saves on change sends its form POST before the click returns
  (reproduced on a fixture, every time). An edited value that equals the id in the URL
  (status 2 on product 2) was taken for the record's id and kept as a default; only values
  that follow the id across several captures are bound to it. And a static difference is
  judged for each capture on its own, since the comparison reports a name once.

- **A saved workflow sends nothing it need not, and waits for whatever kind of save it saw**
  (#127 leftovers; local fixtures only, not yet run on the real site). Three rules:

  A replay whose value steps all found the record as asked (a switch already in the wanted
  state, a box that already held exactly the text, read before filling) does not click the
  confirmed click(s) that follow. The run is a success with `submitted: false` and says the
  record already had the values. A save is not free: it moves the update time and on some
  sites rewrites fields. A `select` step counts as a change (its value is not compared), and
  the rule looks at every value step of the run so far, not per form.

  A confirmed click whose effect was neither a form POST nor a navigation gets the last
  non-GET request its document sent during the step as `expect` (a JSON `PUT` by fetch, an
  upload); the body is not stored. At replay a 4xx/5xx answer, or a 2xx JSON answer with an
  error flag (the `json_error` rule of captured XHR forms), fails the step with
  `requires_review`. When a click sends several writes, the last one is expected; when it
  sends a urlencoded pre-check and then a JSON save, the form POST still wins.

  At `done`, when the last confirmed click has shown no effect of its own, the session waits
  for the network to go quiet (the plain discover's wait: 3 s minimum, 15 s maximum) and says
  so. No wait otherwise. A form POST or navigation that starts in that wait is credited to
  the click; a fetch/XHR that starts then is still outside the click's step and is not.

  Review found three ways the evidence said more than was seen, each reproduced on a fixture.
  Waiting for "the expected request" stops at the first match, so a click that sends the
  same write twice passed on a first 200 and never looked at a second 422: every matching
  request up to the page going quiet must now be answered and accepted. The headers of an
  answer are not the answer: a JSON body that never finished fell through to "status only"
  success, and is now a failure after the same bounded wait. And "nothing was sent" was
  decided from the skipped click alone, while a later switch that saves itself had sent a
  request: the sentence now requires that no value step changed and no request was seen.

- **A list of controls says what each one holds, or a step cannot be confirmed** (#133). The
  interactive list named a grid's row checkboxes without saying which were ticked, and a box
  just filled was listed with no value. Now a checkbox, radio or switch shows `[x]`, `[ ]` or
  `[-]`, a text box `= "value"` (40 characters), a dropdown its chosen option, and an element
  that opens `(expanded)` / `(collapsed)`. Checked and expanded come from the accessibility tree read
  the list is already built from. The tree does not say a box is a password or what it is
  named, so every control that holds a value (a dropdown too: an input with a list takes typed
  text) is asked for type, names and value in one batch (the value listed must be the one the
  check was made for, and a typed secret is masked before the value is cut) and the
  `fill` rule is applied: a password or secret-named box shows `= (hidden)`, as does any box
  that was not asked or did not answer. Numbering, the `[@N]` text of the LLM tier and saved
  selectors are unchanged. A native `<select>` always reports "collapsed", so a closed
  dropdown says nothing.
- **A token in a meta tag is matched by value, in the browser's own document** (#133). Many
  sites keep the CSRF token in `<meta name="csrf-token">` and a script copies it into a posted
  field (`authenticity_token`, `_token`) or an `X-CSRF-Token` header; neither is a hidden
  input, so the field was refused as a secret (or kept as a literal under a plain name) and
  the header was never sent. Now a posted value that is token-like (16 characters or more, no
  whitespace) and is the content of exactly one meta name is stored as `from: page` plus the
  meta name, and a captured fetch/XHR header whose name holds `csrf` or `xsrf` likewise
  (`meta_headers`: the only captured header a run replays besides `X-Requested-With`). The
  comparison uses the meta tags read in the browser just before the confirmed click, not the
  HTTP copy read for registration: a server that hands out another token per page load gives
  the two reads different tokens, and the first fixture showed exactly that. A run reads the
  meta tag from the page read it already makes and refuses before sending when the tag is
  missing or there with different contents. Checked on local fixtures only: the benchmark
  admin uses a hidden input. A token in a script variable, one the script transforms, and a
  CSRF header filled from a cookie or a hidden input are still not re-read; registration says
  when a captured CSRF header will not be sent.
- **A file input left empty is not an upload** (#133). A browser posts a part for every file
  input, chosen or not: an untouched one is `filename=""`, `application/octet-stream`, no
  content. "Any file part refuses the form" therefore refused every edit form with an
  optional image or attachment, although nothing was uploaded. An empty file part (empty
  filename and zero-length body) is now a marker on the capture (`empty_files`: the count of
  text fields before it, and its name), never a field or an argument, and a run sends the
  same empty part at that position so the server sees what the browser sent; `run --har`
  lists it by name with `fileName: ""`. A part with a filename or any content still refuses
  the form at capture: uploading files stays out of scope. Captures of one step merge only
  when all of them posted the same empty file fields. Limits: the position is a count of text
  fields, so it shifts when a run omits or adds fields; a file the record already holds is
  kept or dropped as the server treats an empty part from a browser, which is the site's
  rule, not ours. Checked on a local fixture with real Chromium only.
- "Could not check" is not "is a secret" (#148). A `fill` whose box cannot be inspected (the
  page is leaving) still has its value hidden in the transcript and kept out of everything
  saved, but it is recorded as uninspected, and the step says so. At registration a field is
  refused for its own name or its password type only; one that merely posts an uninspected
  value becomes a required argument with no stored value, and the note says why. Limits: the
  value is matched as a substring, so a short one ("9") that also occurs in the path or a field
  name refuses the action (with a message that says this); the inspection failure is forced in
  the test, not raced; the step is also listed among those whose edited field is unclear.

## Process notes

- CodeRabbit is rate-limited often; a green "Review rate limited" check means *not reviewed*.
- Its useful finding so far was a path the fix missed (generated client), not style.
- **Worktrees and editable installs.** `pip install -e` points at the main checkout, so
  `python3 -m pytest` inside a git worktree imports main's source and tests the wrong code.
  Use `PYTHONPATH=src` in a worktree. All five parallel agents hit this independently.
- **Parallel branches on one file mean serial merges.** Five PRs touching `cli.py` and
  `direct_api.py` had to be merged one at a time, with main merged into each next one. Parallel
  writing saved time; integration did not parallelise. Split by file where possible.
- A `git stash` is shared across worktrees; agents used a patch file or `git checkout main -- src`
  to prove a test fails without the fix.
- CodeRabbit's best findings were again about seams and legacy data (a legacy row being repointed
  at another port, IPv6 hosts losing their cookie file), not style.
- A new feature in a new module cannot be seen failing "without the fix" test by test: the test
  file fails at import. Disable one branch of the new code instead to prove a test bites.
- Registry actions come back in name order, not insertion order; do not rely on position.
- Playwright facts that cost time: `route.continue_(headers=...)` re-sends the headers on every
  redirect hop (a stored secret reached another host); `route.fetch` + `fulfill` makes Chromium
  block the page's requests to other loopback hosts; `request.headers` omits `Cookie` (use
  `headers_array()` after the response); page event handlers run in the context of whoever started
  the browser, so in a daemon session a ContextVar must be read at attach time.
- Test stubs that replace a whole collaborator (`DirectAPIExecutor._auth`) break silently when
  that collaborator gains a method: the tier raised, and the router fell through to the browser.
- Do not exercise credential storage against the developer's real keychain; patch `keyring` with
  an in-memory dict and drive the CLI in-process.
- A test that greps rendered `--help` passes locally and fails in CI, where Rich colours the
  output and splits flag names with escape codes. Assert on the command's options instead.
- Read-only code paths (shell completion) must check the registry file exists before opening it:
  opening `SiteRegistry` creates the database.
- Tests that inspect a library's classes (`isinstance(param, click.Argument)`) break across
  Typer versions between a laptop and CI; drive the behaviour (the completion protocol) instead.
- A new registry table needs no migration step (`CREATE TABLE IF NOT EXISTS`); only new columns do.
- A wait loop that polls "no check pending" can hang on a stale check; bound every polling loop.
- The same lesson needed a third fix: the generated tests' client also had to send
  `Accept: application/json`. A fixture that answers JSON regardless of `Accept` hid it again;
  the test server now serves a page unless JSON is asked for.
- A negative test ("writes no row", "does not fail") passes without the feature. Prove it by
  breaking the guard, not by reverting the feature.
- New code in parallel branches meets at merge: generated tests assumed every action has a client
  method, and GraphQL operations have none. Each seam so far was found by asking "what does the
  other branch's new thing do to mine?" before merging.
- Forced worktree removal is blocked in this setup; work from a detached checkout and push with
  `git push origin HEAD:<branch>`.
- A feature that reads response headers must be checked on the generated-client path, which is
  the default and returned the body only: the rate-limit block was invisible on a real API until
  the headers were captured there as well (third time the two paths drifted).
- Send work back when it is wrong rather than patching around it: the path-parameter and cursor
  PRs were reworked by the agents that wrote them, with the failing cases stated exactly.
- A faster default must be checked where it could lose data: after the quiet wait, three real
  admin pages still yielded the grid endpoint with all 8 parameters and its shape. The gain on
  that site was small (10–16 s), because the page itself keeps loading; simple pages gain most.
- Quote the agent's numbers only after re-checking the two that matter (the fixed wait in the
  code, the dead API in a real browser) — both were confirmed before anything was posted.
- The suite now takes about seven minutes and includes many real-browser tests with timing
  assertions. One full run on a busy machine had a single failure that did not recur in the next
  full run and could not be identified afterwards. Capture failing test names on every full run
  (`-p no:cacheprovider` plus a grep for FAILED), and treat an unexplained failure as open.
- A context-usage hook that reflects the long parent session also fires inside fresh subagents;
  one stopped after three tool calls. Tell a new agent what the figure measures.
- Two branches adding the same helper conflict in every file that uses it; when parallel work
  must share a seam, land one first and have the other adopt it.
- An agent cut off by a network outage left its work uncommitted in its worktree; resuming it
  (rather than starting over) finished the task in one step. Check the worktree before relaunching.
- `gh` shares a 5,000/hr API quota across all agents; avoid tight polling.
- zsh does not word-split a variable holding a command; `--include=*.py` needs quoting.

- A flaky test's failing assertion says which stage failed: in #146 every assertion on the
  transcript had passed (the late save was seen and offered) and only the registry check failed,
  so the save was refused at registration, not lost. Why it was refused is inferred, not observed
  (the CI log has no transcript): the fixture sent the save on a 0.9 s timer while the script
  filled a field to pass the time; if the page leaves while a fill's element is being inspected,
  the element counts as a secret field, the typed `9` becomes a secret and the save (price=9)
  is refused. Forcing that inspection to fail locally gives exactly the CI result. Fixtures now
  send a late request on events (the check answered, a scripted step ran), never on a timer
  raced against steps. Found on the way and fixed: `done` did not wait when the last click had
  only sent a fetch/XHR form POST, so a save following a slow pre-check was lost.

- A positioning document makes claims about this tool as well as about others, and the first
  draft of the December 2026 direction checked only the others. Review of #150 found two
  overstatements, both confirmed in the code: "multipart" where only text-only multipart is sent,
  and "confirmation, sent once, never another tier" stated for writes in general when the
  `--submit` gate covers form submissions and workflows saved by `discover --interactive`. A
  discovered non-GET API action or GraphQL mutation is sent without confirmation (it is not
  retried, and another tier tries it only when the request provably did not run). The first
  correction was itself too broad: "saved workflows" included steps remembered from an LLM-driven
  run, which replay without `--submit` (`--cache-steps` was the opt-in), and "never another tier"
  is true of a form submission only. There are four kinds of write with four sets of rules; read
  `router.py`, `direct_api.py` and `step_cache.py` and list them one by one.

- A full test pass on 8 December 2026 (offline suite, live tests, experiments, then the CLI by
  hand on real sites in a fresh data directory) found what 1,346 passing tests did not:
  `run --grep` and `--keys-only` filtered the result envelope (`outcome`, `data`, `headers`...)
  instead of the answer, so `--grep name` printed `{}`. The filter function had eight unit tests
  and no test through the command; the envelope grew around it later. A helper tested alone says
  nothing about where it is applied: each output option needs one test through `run`.
- The experiments are not run by CI and had drifted. Experiment 9 failed on three of nine APIs,
  for three different reasons, none a recent regression (the v0.7.0 sources give the same result):
  REST Countries retired `v3.1` (a redirect to a "deprecated" JSON), the Met Museum search answers
  410 and its API refuses the default `python-httpx` User-Agent, and USGS's `/fdsnws/event/1/count`
  has its version segment `1` read as a required `{id}`. The script swallows the client's
  exceptions, so the table only says "Client works: no"; print the error.
- A `--header` given to `discover --table` is not saved (by design), so the action it registers
  can fail on the next plain `run`: Wikipedia answered the discovery with the header and the run
  without it with 403 "Please set a user-agent".

- A test that invokes a command through `CliRunner` with the router patched still runs the
  command's start-up: `run` calls `get_config()` and opens the registry, in the developer's real
  data directory unless `XDG_DATA_HOME` is set. Review of #151 caught the new filter tests doing
  that. There is no shared `conftest.py`; each test file isolates itself, so a new file that
  invokes the CLI must copy the `_isolate_data` fixture. `test_agent_config.py`, `test_crawl.py`
  and `test_search.py` invoke the CLI without it (not checked which commands they reach).

## Open questions

- Form submission evidence (#123): the fix is checked on a fixture imitating the Magento
  behaviour, not re-run on the real admin. A site that confirms a save in plain words after
  redirecting elsewhere is reported for review; a stylesheet-hidden error on a landing page
  without a success element still fails the run; the cookie carry is on the submit path only.
- Form submission (`--form-submit`): first exercised against a local fixture only (see #123).
  The pressed button's name is not sent, a typed password cannot be supplied, multipart forms
  are refused, error detection is by class name (`error`, `errorlist`, `invalid-feedback`...),
  `run --session` and MCP callers cannot confirm, and a later full discover puts the action in
  the generated client as a plain POST to the page path, which is not a submission.
- Mutate and navigate tasks (96 of 182 on shop-admin) are untested.
- Table actions: path parameters (#75) and header-aware selection (#74) landed; actions registered
  earlier with literal paths are not upgraded. Review ratings live on the review edit page,
  which is a form, not a table, so the 20 rating tasks are still unreachable.
- Ties: "top-2 best-selling" with two products tied for second failed the scorer. The tool
  returns rows in report order; how to answer a tie is the caller's decision.
- Multi-page discover waits the full capture window on every page (about 15 s each).
- If discovery itself runs logged out, the stub response is what gets recorded as "expected".
- Stored cookies are one jar per host. Two apps on one host that use the same cookie name and
  path overwrite each other, and `store_cookies` replaces the whole jar.
- HAR export now covers all tiers and `--session`; URL-path secrets (Magento `/key/<hash>/`),
  nested JSON bodies, popups and service-worker requests are not covered.
- Stored headers are Chromium-only in the browser and are not sent by crawl, monitor or extract.
- `--header` is sent by the browser to every host the page contacts, third parties included.
- Colliding operation IDs (`_2` suffixes) fall back to raw HTTP because the executor is not given
  the action name.
- Shell completion: bash treats `:` as a word break, so nothing is offered after the colon of a
  `host:port` site (zsh and fish are fine). Not tried in a real interactive shell.
- Rate limits: `X-RateLimit-*` headers are read and reported, and a walk stops at `remaining: 0`,
  but nothing throttles before a request. `--all-pages` covers page-number, offset, `Link` and
  cursor styles on GET; Stripe-style `starting_after`, relative next URLs, MCP and table actions
  are not covered, and a legitimately repeated page now stops the walk as incomplete.
- Spec history has no retention limit and is not wired to self-healing.
- GraphQL: checked against a public demo API through a replayed trace, not through a browser
  capture of a real GraphQL site. No introspection, subscriptions, GET queries, persisted queries,
  `--all-pages` or generated-client methods.
- Generated tests: most parameterised reads skip, because discovery records no example for
  `{id}` path parameters.
- Response bodies: the wait for a body is capped at 10 s; a longer stream is recorded without one.
- Path parameters: a JSON:API body (`{"type": "users"}`) echoes its own route name and would
  still merge; two-letter values stay literal; a later single-value capture adds a literal action
  beside a known pattern. Experiment 13's two-repo GitHub capture is too small to parameterise.
- Streams: `fetch()`-based event streams are discovered without event names; WebSockets are
  listed but not runnable, and a WebSocket-only page still reports no API traffic. An open event
  stream makes the page load twice during capture.
- Quiet wait: a call fired later than the minimum wait plus the quiet window after the last
  activity is missed (use `--wait`); on a page holding an open event stream or long-poll the
  navigation's own network-idle condition still costs about 30 s before the wait begins.
- WebMCP: listing only, behind `--webmcp`, using a testing API the bundled Chromium 145 has and
  later versions removed; execution waits for Playwright to bundle Chromium 150+.
- Accessibility tree: Chromium main frame only, no iframes.
- Step cache (#102): exercised with a scripted stand-in for the LLM against local pages only;
  never run against a real site. Only flat text results are remembered.
- Interactive discovery (#107): checked with a scripted session on a real site, never on a real
  terminal; a real Ctrl-C at the prompt and the hidden-input path are untested. Calls arriving
  more than about 3 s after a step are reported with the next step.
- An intermittent test failure is unidentified: one failure in one full run while several
  agents were driving browsers on the same machine; five consecutive full runs on the idle
  machine afterwards all passed (1094 each). Most likely a timing assertion in a real-browser
  test under load, but the test was never named, so it stays open.
- Page and form actions: a path can now hold one action per kind, and `--har` records standard
  non-credential headers given with `-H` (#117); no action reads JSON embedded in page scripts
  (product material). A form action reads only controls inside a `<form>`; forms built
  by JavaScript (the product edit page) yield nothing. A page can hold only one kind of HTML
  action. The direct-API tier does not follow redirects, so a page action's URL is the one asked.
- Local API server (#9): `serve` is tested against a local fixture only, never a real site. One
  request at a time; loopback only (no team gateway, no TLS); actions without an endpoint take
  no arguments; a credential the upstream returns transformed (base64, URL-encoded) is not
  scrubbed. The issue's FastAPI code generator and webhooks are not built.
- Confirmation covers form submissions and workflows saved by `discover --interactive`. A
  discovered non-GET API action, a GraphQL mutation and remembered LLM-driven steps run without
  `--submit`; whether every write should need it is
  undecided (see RESEARCH-DIRECTION-2026-12.md).
- Direct HTTP (the API tier, table and page actions, the generated client, `scrape`) sends no
  User-Agent of its own, so the default `python-httpx/x` goes out. Two real sites refuse it
  (Wikipedia, the Met Museum API). Undecided: a default that names site2cli, or the browser's
  value seen at discovery.
- A numeric path segment that never varies across captures (`/event/1/count`, an API version)
  becomes a required `{id}`; `v1` is recognised as a version, a bare `1` is not.
- A site whose API is on another host (hn.algolia.com calls `*.algolia.net`) yields no endpoints;
  the diagnostics say "other domain" but there is no option to keep such a host. The diagnostics
  also print that request's full URL, query-string API key included.
- `experiments/` is outside CI and lint: 68 ruff findings, and experiment 9's API list is stale.
