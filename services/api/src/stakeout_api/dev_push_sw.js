self.addEventListener("push", (event) => {
  const alert = event.data.json();
  event.waitUntil(
    self.registration.showNotification(alert.title, {
      body: alert.body,
      tag: alert.alert_id,
      data: { url: alert.url },
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = event.notification.data.url;
  if (url) event.waitUntil(clients.openWindow(url));
});

self.addEventListener("activate", (event) => event.waitUntil(clients.claim()));
