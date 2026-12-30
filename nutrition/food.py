"""Продукти, яких людина не їсть, і продукти, які любить.

Вибір — це список позначок: код групи («dairy») або id продукту рядком («12»).
Заборона жорстка: страва з таким продуктом не потрапляє ні в раціон, ні в заміни.
Вподобання м'яке: страви з такими продуктами двигун бере охочіше (LIKE_BONUS у planner.py).

Де лежить вибір: хто увійшов — у профілі, і лише там (старе посилання заборону не обійде).
У гостя — в адресі (?ban=dairy.12&like=7), а копія в сесії: якщо сторінку відкрили без цих параметрів,
saved_choices_redirect поверне їх в адресу, тож заборона не губиться між сторінками.
"""
from collections import namedtuple

from .models import Product, Profile

Group = namedtuple('Group', 'code field name label')
GROUPS = (
    Group('meat', 'is_meat', "м'ясо", "Без м'яса"),
    Group('fish', 'is_fish', 'риба й морепродукти', 'Без риби й морепродуктів'),
    Group('dairy', 'is_dairy', 'молочне', 'Без молочного'),
    Group('gluten', 'has_gluten', 'глютен', 'Без глютену'),
    Group('nuts', 'is_nut', 'горіхи', 'Без горіхів'),
)
GROUP_CODES = {group.code for group in GROUPS}
FOOD_KEYS = ('ban', 'like')        # параметри в адресі
SESSION_KEY = 'food'               # у сесії гостя: {'ban': [...], 'like': [...]}
SEPARATOR = '.'                    # у адресі крапка не кодується, а кома стала б «%2C»

# Чим ще люди називають продукт, коли шукають його у списку
SEARCH_WORDS = {
    'печериці': 'гриби', 'креветки': 'морепродукти', 'куряче філе': 'курка', 'курячі стегна': 'курка',
    'куряча печінка': 'курка субпродукти', 'філе індички': 'індик', 'бринза': 'сир фета', 'моцарела': 'сир',
    'сир кисломолочний': 'творог', 'яйце': 'яйця', 'волоські горіхи': 'грецькі', 'арахісова паста': 'арахіс',
    'паста': 'макарони', 'нут': 'бобові', 'квасоля': 'бобові', 'сочевиця': 'бобові', 'горох': 'бобові',
}


class NotEnoughDishes(ValueError):
    """Заборонено стільки, що на якийсь прийом не лишилось жодної страви."""


def parse_tokens(tokens):
    """Лишає тільки схоже на позначки (код групи чи id), без повторів і в сталому порядку: спершу групи, далі id."""
    tokens = {str(token) for token in tokens}
    groups = [group.code for group in GROUPS if group.code in tokens]
    ids = {int(token) for token in tokens if token.isascii() and token.isdigit() and len(token) < 10}
    return groups + [str(pk) for pk in sorted(ids)]


def split_tokens(raw):
    """«dairy.12» з адреси → ['dairy', '12']."""
    return parse_tokens((raw or '').split(SEPARATOR))


def join_tokens(tokens):
    """['dairy', '12'] → «dairy.12» для адреси."""
    return SEPARATOR.join(tokens)


def read_food(data, user=None):
    """Вибір людини → (не їм, люблю). Для того, хто увійшов, джерело одне — профіль."""
    if user is not None and user.is_authenticated:
        profile = Profile.objects.filter(user=user).first()
        return (parse_tokens(profile.banned), parse_tokens(profile.liked)) if profile else ([], [])
    return split_tokens(data.get('ban')), split_tokens(data.get('like'))


def save_food(request, banned, liked):
    """Зберігає вибір: у профіль, а для гостя — копію в сесію."""
    if request.user.is_authenticated:
        Profile.objects.update_or_create(user=request.user, defaults={'banned': banned, 'liked': liked})
    elif banned or liked:
        request.session[SESSION_KEY] = {'ban': banned, 'like': liked}
    else:
        request.session.pop(SESSION_KEY, None)


def session_food(session):
    """Копія вибору гостя з сесії → параметри адреси {ban, like} без порожніх."""
    saved = session.get(SESSION_KEY) or {}
    params = {key: join_tokens(parse_tokens(saved.get(key, []))) for key in FOOD_KEYS}
    return {key: value for key, value in params.items() if value}


def move_session_food(request):
    """Гість увійшов: його вибір додається до збереженого в профілі. Заборони складаємо, а не замінюємо — так безпечніше."""
    saved = request.session.pop(SESSION_KEY, None)
    if not saved:
        return
    profile, _ = Profile.objects.get_or_create(user=request.user)
    profile.banned = parse_tokens([*profile.banned, *saved.get('ban', [])])
    profile.liked = [token for token in parse_tokens([*profile.liked, *saved.get('like', [])]) if token not in profile.banned]
    profile.save(update_fields=['banned', 'liked'])


def is_banned(product, banned):
    """Чи заборонений продукт: сам або разом зі своєю групою."""
    return str(product.pk) in banned or any(group.code in banned and getattr(product, group.field) for group in GROUPS)


def allowed_recipes(recipes, banned):
    """Страви, у яких нема жодного забороненого продукту."""
    if not banned:
        return list(recipes)
    return [
        recipe for recipe in recipes
        if not any(is_banned(ingredient.product, banned) for ingredient in recipe.ingredients.all())
    ]


def food_context(banned, liked):
    """Дані для форми «Вподобання»: групи, список продуктів (вибрані спершу) і короткий підсумок."""
    products = list(Product.objects.filter(recipeingredient__isnull=False).distinct().order_by('name'))
    names = {str(product.pk): product.name for product in products}
    rows = [
        {
            'id': product.pk,
            'name': product.name,
            'search': ' '.join([
                product.name, SEARCH_WORDS.get(product.name, ''),
                *(group.name for group in GROUPS if getattr(product, group.field)),
            ]).lower().replace('’', "'"),
            'groups': ' '.join(group.code for group in GROUPS if getattr(product, group.field)),
            'banned': str(product.pk) in banned,
            'liked': str(product.pk) in liked,
        }
        for product in products
    ]
    rows.sort(key=lambda row: not (row['banned'] or row['liked']))       # сортування стале: далі за абеткою
    group_names = {group.code: group.name for group in GROUPS}
    return {
        'food_groups': [{'code': group.code, 'label': group.label, 'checked': group.code in banned} for group in GROUPS],
        'food_products': rows,
        'banned_names': [name for name in (group_names.get(token) or names.get(token) for token in banned) if name],
        'liked_names': [names[token] for token in liked if token in names],
    }
