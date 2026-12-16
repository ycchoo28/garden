# Frontend and UI

The frontend is Vue 3 with strict TypeScript, built by Rsbuild and run by Bun.
It talks to the API through a client generated from the OpenAPI contract, with TanStack vue-query for caching and zod for validation.

## Shell

`src/app/App.vue` chooses the layout for each page.
Signed-in pages use `src/app/layouts/AppShell.vue`, which shows the brand, the signed-in person, sign-out and the colour choice.
The signed-out page uses `src/app/layouts/BareLayout.vue`, and a route opts into it with `meta: { layout: 'bare' }`.

The application router in `src/app/router.ts` registers global routes and business-module routes.
The home and signed-out pages are in `src/app`; identity and session operations remain in `src/core/users`.
The router asks the API who the person is before it shows a private page.
When there is no session, the browser goes to `/auth/login` and comes back to the page afterwards (`src/shared/redirects.ts`).

### Ownership direction

[ADR 0026](adr/0026-business-ownership-and-reporting-reads.md) assigns global pages, layouts and navigation composition to the application layer.
The application assembles module navigation using generic navigation types and permission filtering from Shared.
Business pages remain in their owning modules; theme tokens and generic components remain Shared.
Central route registration does not require a central directory for business pages.

## Colour

Every colour comes from a token.
The tokens are in `frontend/src/styles.css` and in the PrimeVue preset in `frontend/src/shared/ui/theme.ts`.
Screens and components use token classes such as `text-muted`, `bg-surface` and `border-line`.

`scripts/check-ui-colours.sh` fails when a file names a palette colour or a literal colour value.
The only files allowed to name colours are `styles.css` and `theme.ts`, and the generated client is skipped.

## Dark mode

Dark mode is one class, `app-dark`, on the `<html>` element.
`public/color-mode.js` sets it before the first paint, and `src/shared/ui/colorMode.ts` lets the person change it.
With no saved choice, the app follows the system setting.

## Shared components

- `PageHeader` shows a page's one `h1`, a line of description and its actions.
- `SectionCard` is a titled region. It is named by its title, so people and tests can find it by name.
- `SkipLink` lets keyboard users jump past the header.

## Offer the next step

Use it when an operation leaves one obvious next step ([ADR 0033](adr/0033-next-steps-come-from-the-server.md)).
The server sends the steps as `next_steps`; the screen never works them out.

- Open a PrimeVue `Dialog` only right after the person's own action succeeded, and only when `next_steps` has exactly one step.
  Never open it because a page loaded.
- The header names the step (`label`), the body says why (`reason`), the primary button opens the step, and "Later" is a secondary button.
- The primary button opens the step, such as an upload form or a filtered page, and never runs it.
  A critical step still confirms.
- Remember "Later" in the browser for that record and `kind`, and forget it when the step's state changes.
- The page that manages the record shows the whole list in a `SectionCard` named "Next step", with one button per step.

The shared `NextStepDialog` and `NextStepCard` in `frontend/src/shared/ui` do this, with `stepToOffer` and `rememberLater` for the one-step rule and "Later".
The knowledge batch page is the first to use them.

## Checks

`just frontend-check` runs the type check, the lint with boundaries rules, the unit tests and the colour check.
`just e2e` starts the API, worker, embedder and web app against a fresh `garden_e2e` database and runs the Playwright browser tests across the portal.
