// Галочки «куплено» працюють і без інтернету: спершу записуємо їх на телефоні, а на сервер відправляємо, щойно є зв'язок.
// Без JavaScript ті самі форми працюють звичайним способом.
//
// На телефоні (localStorage) лежить: {owner, lists: {ключ списку: {t, items: {id продукту: {bought, sent}}}}}
//   sent: false — сервер ще не знає про цю галочку;
//   sent: true  — сервер уже зберіг, але збережена на пристрої копія сторінки ще стара. Тому галочку
//                 пам'ятаємо, доки не оновимо копію: інакше без інтернету відкрилась би сторінка без неї.

const STORAGE_KEY = 'ettino-checks';
const FAILED_KEY = 'ettino-checks-failed';  // сервер відхилив галочки — скажемо про це після перезавантаження
const MAX_LISTS = 20;                       // скільки списків пам'ятаємо на телефоні; найстаріші забуваємо

const lists = [...document.querySelectorAll('.shopping-list[data-list-key]')];
const owner = lists[0]?.dataset.owner;
// Звідси беремо адресу для відправки й токен CSRF: форма «Зняти всі галочки» є біля кожного списку
const endpoint = document.querySelector('[data-bought-progress] form');

function load() {
    try {
        const state = JSON.parse(localStorage.getItem(STORAGE_KEY));
        // Галочки іншої людини (вийшла з акаунта, увійшла інша) не застосовуємо і не відправляємо
        if (state && state.owner === owner && state.lists) return state;
    } catch (error) { /* зіпсований запис — починаємо з чистого */ }
    return {owner, lists: {}};
}

function save(state) {
    const keys = Object.keys(state.lists).sort((a, b) => state.lists[b].t - state.lists[a].t);
    keys.slice(MAX_LISTS).forEach((key) => delete state.lists[key]);
    try {
        localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch (error) { /* пам'ять браузера переповнена або вимкнена: галочка лишиться лише до перезавантаження */ }
}

function unsentItems(list) {
    return Object.entries(list.items).filter(([, item]) => !item.sent);
}

// Показує галочку на сторінці так само, як її намалював би сервер
function showBought(li, bought) {
    li.classList.toggle('is-bought', bought);
    const form = li.querySelector('form.check-form');
    form.querySelector('input[name="bought"]').value = bought ? '0' : '1';
    form.querySelector('button').setAttribute('aria-pressed', bought ? 'true' : 'false');
}

function updateProgress(list) {
    const progress = list.previousElementSibling;
    if (!progress || !progress.matches('[data-bought-progress]')) return;
    const count = list.querySelectorAll('li.is-bought').length;
    const total = Number(progress.dataset.total) || 1;
    progress.querySelector('[data-bought-count]').textContent = count;
    progress.querySelector('[data-bought-bar]').style.width = `${Math.round(count / total * 100)}%`;
}

// Сервер відхилив галочки — кажемо про це над списком
function showFailedNote() {
    const note = document.createElement('div');
    note.className = 'message message-error';
    note.setAttribute('role', 'status');
    note.textContent = 'Не вдалося зберегти частину галочок. Постав їх, будь ласка, ще раз.';
    (document.querySelector('[data-bought-progress]') || lists[0]).before(note);
}

// Галочки з телефону поверх сторінки: вона могла відкритись зі збереженої копії, де їх ще нема
function applySaved(state) {
    for (const list of lists) {
        const saved = state.lists[list.dataset.listKey];
        if (!saved) continue;
        for (const li of list.querySelectorAll('li[data-product]')) {
            const item = saved.items[li.dataset.product];
            if (item) showBought(li, item.bought);
        }
        updateProgress(list);
    }
}

// Записує галочки на телефоні й одразу показує їх на сторінці
function record(list, changes) {
    const state = load();
    const key = list.dataset.listKey;
    const saved = state.lists[key] || (state.lists[key] = {t: 0, items: {}});
    saved.t = Date.now();
    for (const [li, bought] of changes) {
        saved.items[li.dataset.product] = {bought, sent: false};
        showBought(li, bought);
    }
    save(state);
    updateProgress(list);
}

// Один запит: усі продукти списку, які треба позначити купленими (або зняти позначку)
async function send(key, ids, bought) {
    const data = new FormData();
    data.append('csrfmiddlewaretoken', endpoint.querySelector('input[name="csrfmiddlewaretoken"]').value);
    data.append('list_key', key);
    data.append('bought', bought ? '1' : '0');
    ids.forEach((id) => data.append('product', id));
    const response = await fetch(endpoint.action, {
        method: 'POST', body: data, headers: {'X-Requested-With': 'fetch'}, credentials: 'same-origin',
    });
    if (!response.ok) throw new Error(response.statusText);
}

let syncing = false;
let syncAgain = false;

// Відправляє на сервер усе, що ще не відправлено. Без інтернету чекає наступної нагоди
async function sync() {
    if (syncing) {
        syncAgain = true;
        return;
    }
    syncing = true;
    try {
        do {
            syncAgain = false;
            await syncOnce();
        } while (syncAgain);
    } finally {
        syncing = false;
    }
}

async function syncOnce() {
    for (const [key, list] of Object.entries(load().lists)) {
        const unsent = unsentItems(list);
        for (const bought of [true, false]) {
            const ids = unsent.filter(([, item]) => item.bought === bought).map(([id]) => id);
            if (!ids.length) continue;
            try {
                await send(key, ids, bought);
            } catch (error) {
                if (error instanceof TypeError) return;   // мережі нема: галочки лишаються на телефоні до наступної нагоди
                // Сервер відхилив (наприклад, сесія застаріла): забуваємо ці галочки й показуємо, що насправді збережено
                const state = load();
                delete state.lists[key];
                save(state);
                sessionStorage.setItem(FAILED_KEY, '1');
                window.location.reload();
                return;
            }
            // Позначаємо відправленими лише ті галочки, які людина не змінила, поки йшов запит
            const state = load();
            const items = state.lists[key]?.items || {};
            ids.forEach((id) => {
                if (items[id] && items[id].bought === bought) items[id].sent = true;
            });
            save(state);
        }
    }
    const state = load();
    if (Object.values(state.lists).some((list) => unsentItems(list).length)) return;
    if (lists.some((list) => state.lists[list.dataset.listKey])) {
        await refreshSavedCopy();
    }
}

// Сервер усе знає — просимо service worker оновити збережену копію сторінки, і тоді галочки на телефоні вже не потрібні
async function refreshSavedCopy() {
    try {
        const response = await fetch(window.location.href, {headers: {'X-Ettino-Refresh': '1'}, credentials: 'same-origin'});
        if (!response.ok) return;
    } catch (error) {
        return;   // зв'язок зник — спробуємо наступного разу
    }
    const state = load();
    for (const list of lists) {
        const key = list.dataset.listKey;
        const saved = state.lists[key];
        if (!saved) continue;
        for (const [id, item] of Object.entries(saved.items)) {
            if (item.sent) delete saved.items[id];
        }
        if (!Object.keys(saved.items).length) delete state.lists[key];
    }
    save(state);
}

document.addEventListener('submit', (event) => {
    // Одна галочка
    const form = event.target.closest('form.check-form');
    if (form) {
        event.preventDefault();
        const li = form.closest('li');
        record(form.closest('.shopping-list'), [[li, !li.classList.contains('is-bought')]]);
        sync();
        return;
    }
    // «Зняти всі галочки»: знімаємо кожну поставлену окремо — так це працює і без інтернету
    const reset = event.target.closest('[data-bought-progress] form');
    const list = reset?.closest('[data-bought-progress]').nextElementSibling;
    if (list && list.matches('.shopping-list[data-list-key]')) {
        event.preventDefault();
        record(list, [...list.querySelectorAll('li.is-bought[data-product]')].map((li) => [li, false]));
        sync();
    }
});

if (lists.length && endpoint) {
    if (sessionStorage.getItem(FAILED_KEY)) {
        sessionStorage.removeItem(FAILED_KEY);
        showFailedNote();
    }
    applySaved(load());
    sync();
    window.addEventListener('online', sync);
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') sync();
    });
}
