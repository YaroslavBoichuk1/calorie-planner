"""PWA: Ettino можна поставити на телефон як застосунок і відкривати вже переглянуті раціони без інтернету.

Три адреси:
- маніфест — назва, кольори й іконки для встановлення;
- /sw.js — service worker, який кешує сторінки (лежить у корені сайту, бо керує лише адресами під своєю);
- сторінка «Нема інтернету» — її service worker показує, коли сторінки ще нема на пристрої.
"""
import hashlib
import json

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.http import require_safe

THEME_COLOR = '#F1F1EE'   # тло сторінок (--bg у style.css): ним телефон фарбує рядок стану й екран запуску

# Файли, які service worker кладе на пристрій одразу після встановлення: без них офлайн-сторінки були б без стилів
PRECACHE_STATIC = [
    'nutrition/style.css',
    'nutrition/fonts/onest-cyrillic.woff2',
    'nutrition/fonts/onest-cyrillic-ext.woff2',
    'nutrition/fonts/onest-latin.woff2',
    'nutrition/fonts/onest-latin-ext.woff2',
    'nutrition/confirm.js',
    'nutrition/goal.js',
    'nutrition/swap.js',
    'nutrition/food.js',
    'nutrition/shopping.js',
    'nutrition/pwa.js',
    'nutrition/favicon.svg',
]

# Сторінки, які можна відкрити без інтернету, якщо людина вже відкривала їх онлайн (варіант A).
# Вхід, профіль, адмінка й «Сільпо» сюди не потрапляють: там або паролі, або живі ціни й кошик.
CACHED_PAGES = ['planner', 'shopping', 'plan_list', 'calorie_norm', 'privacy']

# Після цих дій збережені на пристрої сторінки стираються: там міг бути чужий або вже видалений акаунт
CLEAR_CACHE_ON = ['login', 'logout', 'register', 'delete_account']


@require_safe
def manifest_view(request):
    """Маніфест: як застосунок виглядає після встановлення на телефон чи комп'ютер."""
    manifest = {
        'name': 'Ettino',
        'short_name': 'Ettino',
        'description': 'Раціон на день чи тиждень під твої калорії й БЖВ, зі списком покупок.',
        'lang': 'uk',
        'start_url': reverse('planner'),
        'scope': '/',
        'display': 'standalone',
        'background_color': THEME_COLOR,
        'theme_color': THEME_COLOR,
        'icons': [
            {'src': static('nutrition/icon-192.png'), 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
            {'src': static('nutrition/icon-512.png'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
            # «maskable»: знак з запасом по краях, щоб Android міг обрізати іконку колом чи квадратом
            {'src': static('nutrition/icon-maskable-512.png'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
        ],
    }
    return JsonResponse(manifest, content_type='application/manifest+json', json_dumps_params={'ensure_ascii': False})


def service_worker_config():
    """Що service worker має знати про сайт: адреси файлів, сторінок і версію кешу."""
    precache = [static(name) for name in PRECACHE_STATIC] + [reverse('offline')]
    # Версія змінюється, коли змінюється будь-який файл: на сервері в назві файлу є його хеш (style.abc123.css)
    version = hashlib.sha256('\n'.join(precache).encode()).hexdigest()[:12]
    return {
        'version': version,
        'staticUrl': settings.STATIC_URL,   # не static(''): на сервері для порожнього шляху нема запису з хешем
        'offline': reverse('offline'),
        'precache': precache,
        'pages': [reverse(name) for name in CACHED_PAGES],
        'clearOn': [reverse(name) for name in CLEAR_CACHE_ON],
    }


@require_safe
def service_worker_view(request):
    """/sw.js. Віддаємо через Django, а не як статичний файл: так він лежить у корені сайту й знає адреси з хешами."""
    config = json.dumps(service_worker_config(), ensure_ascii=False)
    response = render(request, 'nutrition/sw.js', {'config': config}, content_type='application/javascript; charset=utf-8')
    response['Cache-Control'] = 'no-cache'   # браузер щоразу перевіряє, чи не вийшла нова версія
    return response


@require_safe
def offline_view(request):
    """«Нема інтернету»: service worker показує її, коли потрібної сторінки ще нема на пристрої."""
    return render(request, 'nutrition/offline.html')
