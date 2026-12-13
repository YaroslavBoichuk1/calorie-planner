// Service worker Ettino: відкриває без інтернету раціони й покупки, які людина вже переглядала.
// Сам файл віддає Django (pwa_views.service_worker_view) і підставляє сюди адреси та версію кешу.
const CONFIG = {{ config|safe }};
const STATIC_CACHE = `ettino-static-${CONFIG.version}`;
const PAGES_CACHE = `ettino-pages-${CONFIG.version}`;
const PLAN_DETAIL = /^\/plans\/\d+\/$/;   // збережений раціон: /plans/12/

// Встановлення: одразу кладемо на пристрій стилі, шрифти, скрипти й сторінку «Нема інтернету».
// cache: 'reload' — беремо файли з сервера, а не зі звичайного кешу браузера, де могла лишитись стара копія
self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(STATIC_CACHE)
            .then((cache) => cache.addAll(CONFIG.precache.map((url) => new Request(url, {cache: 'reload'}))))
            .then(() => self.skipWaiting())
    );
});

// Нова версія: стираємо кеші старих версій (у них посилання на старі файли)
self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys()
            .then((names) => Promise.all(
                names
                    .filter((name) => name.startsWith('ettino-') && name !== STATIC_CACHE && name !== PAGES_CACHE)
                    .map((name) => caches.delete(name))
            ))
            .then(() => self.clients.claim())
    );
});

self.addEventListener('fetch', (event) => {
    const request = event.request;
    const url = new URL(request.url);
    if (url.origin !== self.location.origin) return;   // чужі сайти не чіпаємо

    if (request.method !== 'GET') {
        // Форми завжди йдуть у мережу як є. Вхід, вихід, реєстрація й видалення акаунта стирають збережені сторінки
        if (CONFIG.clearOn.includes(url.pathname)) {
            event.waitUntil(caches.delete(PAGES_CACHE));
        }
        return;
    }

    if (url.pathname.startsWith(CONFIG.staticUrl)) {
        event.respondWith(fromNetworkOrCache(request));
    } else if (request.mode === 'navigate' || request.headers.get('X-Ettino-Refresh') === '1') {
        // Другий випадок — shopping.js просить оновити збережену копію сторінки після відправки галочок
        event.respondWith(page(request, url));
    }
});

// Стилі, шрифти, скрипти: з мережі (там їх і так кешує браузер), а без інтернету — копія з пристрою
async function fromNetworkOrCache(request) {
    try {
        const response = await fetch(request);
        if (response.ok) {
            const cache = await caches.open(STATIC_CACHE);
            await cache.put(request, response.clone());
        }
        return response;
    } catch (error) {
        const cached = await caches.match(request);
        if (cached) return cached;
        throw error;
    }
}

function isCachedPage(url) {
    return CONFIG.pages.includes(url.pathname) || PLAN_DETAIL.test(url.pathname);
}

// Адреса, під якою лежить остання відкрита версія сторінки (наприклад, «Раціон» з будь-якими параметрами)
function latestKey(url) {
    return `${url.origin}${url.pathname}?latest`;
}

// Сторінки: завжди свіжі з мережі. Дозволені ще й зберігаємо на пристрої — і показуємо їх, коли інтернету нема
async function page(request, url) {
    try {
        const response = await fetch(request);
        if (isCachedPage(url) && response.ok && response.type === 'basic') {
            const cache = await caches.open(PAGES_CACHE);
            await cache.put(request.url, response.clone());
            await cache.put(latestKey(url), response.clone());
        }
        return response;
    } catch (error) {
        const cache = await caches.open(PAGES_CACHE);
        // 1) саме ця сторінка; 2) остання відкрита з тією ж адресою; 3) «Нема інтернету»
        return (await cache.match(request.url))
            || (isCachedPage(url) && await cache.match(latestKey(url)))
            || (await caches.match(CONFIG.offline))
            || Response.error();
    }
}
