# PillPal phone app (`app/`)

Expo (SDK 58) / React Native / TypeScript. Setup and day-to-day use are in the [project README](../README.md).

```
App.tsx          shell: header, bottom nav, sign-in gate
src/config.ts    server address (EXPO_PUBLIC_API_URL in .env) + preview-mode flag
src/api.ts       server client: fetch, token storage, automatic refresh
src/types.ts     shapes returned by the server
src/model.ts     view models for the screens + adapters
src/store.tsx    <AppProvider> / useApp(): signed-in user, data, actions, 30 s refresh
src/push.ts      push-notification registration
src/theme.ts, src/ui.tsx   colours, styles, small components
src/demo.ts      preview-mode data (used when .env has no server address)
src/screens/     one file per page
```

`.env` holds one line, `EXPO_PUBLIC_API_URL=http://<laptop-ip>:4000/api/v1`. `npm start` / `npm run ip` in the
project folder write it for you; after changing it by hand, start Expo with `npx expo start -c`.

Expo Go on a phone only runs the newest SDK. When Expo Go says the project is incompatible:
`npm install expo@latest && npx expo install --fix`, then `npx expo start -c`.

Push notifications need a development build on a real device; in Expo Go, alerts appear in the 🔔 inbox instead.
Which screen calls which endpoint: [docs/APP_INTEGRATION.md](../docs/APP_INTEGRATION.md).
