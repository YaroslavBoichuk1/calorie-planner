// Реєструє service worker (/sw.js): він дає відкривати вже переглянуті раціони й покупки без інтернету.
// Браузер дозволяє це лише через HTTPS або на localhost; де не вийде — сайт просто працює як звичайно.
const serviceWorkerUrl = document.currentScript.dataset.serviceWorker;
if ('serviceWorker' in navigator && serviceWorkerUrl) {
    window.addEventListener('load', () => {
        navigator.serviceWorker.register(serviceWorkerUrl).catch((error) => console.warn('Service worker:', error));
    });
}
