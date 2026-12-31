# RescueNet Frontend

Vanilla HTML/CSS/JS Progressive Web App (PWA) for RescueNet, served by the FastAPI backend.

## Structure

- `index.html`: Single-page application shell.
- `manifest.webmanifest` & `sw.js`: PWA manifest and service worker.
- `css/style.css`: Application styles and responsive layout.
- `js/`:
  - `core.js`: Core utilities and shared state helpers.
  - `auth.js`: Login, registration, and session handling.
  - `engine.js`: Accident reporting, hospital/ambulance matching, and routing logic.
  - `risk.js`: Client-side risk/hotspot visualization helpers.
  - `views.js` & `pages.js`: UI rendering and page navigation.
  - `ai.js`: Photo verification and first-aid assistant client calls.
  - `app.js`: Application bootstrap.
- `icons/`: App icons.
