const app = window.Telegram?.WebApp;
if (app) {
  app.setHeaderColor?.("#151929");
  app.setBackgroundColor?.("#111523");
  app.disableVerticalSwipes?.();
  app.ready();
  app.expand();
}
