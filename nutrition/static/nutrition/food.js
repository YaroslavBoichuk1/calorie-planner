// Панель «Вподобання». Без JavaScript усе теж працює: якщо позначити обидва поля, сервер вибере «Не їм».

// Група («Без молочного») вже забороняє свої продукти: показуємо це в рядку й не даємо ставити там «Люблю».
function markCovered(form) {
    const banned = new Set([...form.querySelectorAll('[data-food-group]:checked')].map((input) => input.value));
    form.querySelectorAll('.food-row').forEach((row) => {
        const covered = row.dataset.groups.split(' ').some((group) => banned.has(group));
        row.classList.toggle('is-covered', covered);
        row.querySelectorAll('input').forEach((input) => { input.disabled = covered; });
    });
}

document.querySelectorAll('.food-form').forEach(markCovered);

document.addEventListener('change', (event) => {
    const form = event.target.closest('.food-form');
    if (!form) return;
    if (event.target.matches('[data-food-group]')) markCovered(form);

    // «Не їм» і «Люблю» водночас не буває: нове знімає попереднє
    const row = event.target.closest('.food-row');
    if (row && event.target.checked) {
        row.querySelectorAll('input').forEach((input) => { if (input !== event.target) input.checked = false; });
    }
});

// Enter у пошуку не повинен одразу зберігати форму
document.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && event.target.closest('.food-form .swap-search')) event.preventDefault();
});
