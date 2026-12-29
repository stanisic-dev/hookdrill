# 17. A small React screen, served by the API, with the key in the tab

**Problem.** "Why did this webhook not arrive?" needs a list, a history and a button. With only a REST API, that is three curl commands and a JSON puzzle.

**Choice.** React and TypeScript, built by Vite into three static files, which the API serves itself. Nothing else at runtime: no router, no state library, no component library, no chart library. The types of all requests are generated from `openapi.json`; CI fails when they are out of date, so a changed field breaks the build and not the screen.

The rules that are easy to get wrong (reconnect, order of messages, what a gap means) are in two files without React (`ui/src/live.ts`, `ui/src/deliveries.ts`) and are tested with a fake clock.

*The key* is typed in by the user and kept in `sessionStorage`: gone when the tab is closed, and never sent by the browser on its own, so there is no CSRF. The risk is a script injected into the page. Against that, React escapes everything a stranger sent, and a strict Content-Security-Policy only allows our own files and connections to ourselves.

**Rejected.** *Next.js*: solves server rendering and SEO, which an internal tool does not need, and adds a second server. *HTML from the server with htmx*: less code for lists and forms, but the live table with messages out of order needs real state in the browser. *Cookie session*: safer against stolen keys through scripts, but needs users, login, expiry and CSRF protection; Hookdrill has API keys and no users.

**Cost.** Node is needed to build (only in the first stage of the Docker image). Dependencies of the build tools need updates.

**When I would choose otherwise.** As soon as several people with different rights use it: single sign-on (OIDC) and a session cookie that scripts cannot read.
