self.addEventListener('push', function(event) {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch(e) {}
  const title = data.title || 'Mercedes Dashboard';
  const options = {
    body: data.body || 'Otomasyon çalıştı',
    icon: '/apple-touch-icon.png',
    badge: '/apple-touch-icon.png',
    data: data,
    requireInteraction: false
  };
  // Show system notification AND forward cmd_result to open page tabs
  event.waitUntil(
    self.registration.showNotification(title, options).then(function() {
      if (!data.cmd) return;
      return clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function(cs) {
        cs.forEach(function(c) {
          c.postMessage({ type: 'cmd_result', cmd: data.cmd, success: data.success,
                          title: data.title, body: data.body });
        });
      });
    })
  );
});

self.addEventListener('notificationclick', function(event) {
  event.notification.close();
  event.waitUntil(
    clients.matchAll({type: 'window', includeUncontrolled: true}).then(function(clientList) {
      for (const client of clientList) {
        if (client.url === '/' && 'focus' in client) return client.focus();
      }
      if (clients.openWindow) return clients.openWindow('/');
    })
  );
});

self.addEventListener('install', function() { self.skipWaiting(); });
self.addEventListener('activate', function(event) { event.waitUntil(clients.claim()); });
