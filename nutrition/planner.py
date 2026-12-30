import itertools
import random

MIN_DAY_CALORIES = 1200  # ккал на день: менше без нагляду лікаря зазвичай не радять
MAX_DAY_CALORIES = 5000   # ккал на день: вистачає навіть дуже активним; вище порції стають нереально важкими
NO_RECIPES_MESSAGE = "Бракує страв для раціону. Додай їх в адмінці."
VARIANT_JITTER = 0.04      # «Скласти заново»: найбільший випадковий зсув оцінки страви (4 в. п. промаху БЖВ)
VARIETY_PENALTY = 0.025    # скільки промаху БЖВ «коштує» кожне вживання страви за період: більше — різноманітніше, менше — точніше
MAX_MEAL_GRAMS = 800       # г на прийом: важча порція виглядає нереально (2 кг рагу), тож такі страви штрафуємо
MAX_SNACK_GRAMS = 400      # г на перекус: перекус має бути невеликим
HARD_MEAL_GRAMS = 1000     # г: страву, якої на прийом вийшло б більше, на цей прийом не пропонуємо взагалі
HARD_SNACK_GRAMS = 500     # те саме для перекусу
MIN_CHOICE = 6             # якщо легших страв на прийом менше, беремо стільки найлегших
LIKE_BONUS = 0.05          # на скільки охочіше беремо страву з улюбленим продуктом: приблизно як за два менші вживання
HEAVY_PENALTY = 0.01       # скільки промаху БЖВ «коштують» кожні 100 г понад MAX_MEAL_GRAMS (сильніший ламає БЖВ)
SHORTLIST = 15             # скільки страв на прийом перебирати всіма поєднаннями (усі — надто повільно: 34×77×75)
RICHEST = 3                # з них по стільки найбагатших на білок, жир і вуглеводи — щоб було чим урівноважити день
SALAD_SHORTLIST = 8        # і скільки пар «основна страва + салат» додаємо до цього списку
MIN_SALAD_GRAMS = 150      # г: салат до основної страви — невелика порція, від 150…
MAX_SALAD_GRAMS = 250      # …до 250 г
SALAD_GRAMS_PER_CALORIE = 0.25   # між цими межами салат росте разом із прийомом: 800 ккал → 200 г
MAX_SALAD_SHARE = 0.5      # салат дає щонайбільше половину калорій прийому: решта — основна страва
SAME_PRODUCT_SHARE = 0.1   # продукт, що важить хоча б стільки і в страві, і в салаті, — уже повтор (курка + салат із куркою)
SNACK_SHORTLIST = 24       # перекусів небагато, тож на перекус перебираємо майже всі
DAY_PERCENTAGE = {'Сніданок': 0.25, 'Обід': 0.40, 'Вечеря': 0.35}
# Скільки прийомів і як ділити калорії: (від скількох ккал на день, {прийом: частка калорій}).
# На великі калорії трьох прийомів замало: обід на 1200 ккал важив би понад кілограм.
# Тому додаємо перекуси — ситні й невеликі (горіхи, сир, хлібці): 400 ккал займають 100–200 г.
MEAL_SCHEDULES = [
    (0, DAY_PERCENTAGE),
    (2200, {'Сніданок': 0.25, 'Обід': 0.35, 'Перекус': 0.15, 'Вечеря': 0.25}),
    (2800, {'Сніданок': 0.20, 'Ранковий перекус': 0.15, 'Обід': 0.25, 'Денний перекус': 0.15, 'Вечеря': 0.25}),
]
SNACKS = {'Перекус', 'Ранковий перекус', 'Денний перекус'}
WEEK_DAYS = ['Понеділок', 'Вівторок', 'Середа', 'Четвер', "П'ятниця", 'Субота', 'Неділя']


def day_schedule(calories):
    """Прийоми дня під цю норму калорій → {назва прийому: частка калорій}."""
    return next(schedule for start, schedule in reversed(MEAL_SCHEDULES) if calories >= start)


def split_calories(calories, schedule=DAY_PERCENTAGE):
    """Ділить денну норму калорій між прийомами за частками schedule → {назва: ккал}."""
    day_calories = {}
    for name, share in schedule.items():
        day_calories[name] = (calories * share)
    return day_calories


def check_day_targets(day_calories, protein_pct, fat_pct, carbs_pct):
    """Перевіряє ціль дня: калорії в межах, частки БЖВ невід'ємні й разом дають 100 %. Кидає ValueError, якщо ні."""
    if not MIN_DAY_CALORIES <= day_calories <= MAX_DAY_CALORIES:
        raise ValueError(f"Калорії на день мають бути від {MIN_DAY_CALORIES} до {MAX_DAY_CALORIES}.")

    if min(protein_pct, fat_pct, carbs_pct) < 0:
        raise ValueError("Частка білка, жиру чи вуглеводів не може бути від'ємною.")

    total_pct = round((protein_pct + fat_pct + carbs_pct) * 100)
    if total_pct != 100:
        raise ValueError(f"Білок, жир і вуглеводи разом мають давати 100 %, а зараз — {total_pct} %.")


def day_name(index, days_count):
    """Назва дня: від 7 днів — дні тижня по колу, менше — «День N»."""
    if days_count >= len(WEEK_DAYS):
        return WEEK_DAYS[index % len(WEEK_DAYS)]
    return f'День {index + 1}'


def period_totals(days):
    """Підсумки за період: складає day_totals усіх днів → {calories, protein, fat, carbs, cost}."""
    totals = {'calories' : 0, 'protein' : 0, 'fat' : 0, 'carbs': 0, 'cost' : 0}
    for day_info in days:
        add_totals(totals, day_totals(day_info['day']))
    return totals


def shopping_list(days):
    """Список покупок за період: сумує грами кожного продукту за всі дні → {продукт: грами}."""
    grams_by_product = {}
    for day_info in days:
        for meal_info in day_info['day']:
            for item in meal_info['meal']:
                product = item['product']
                grams_by_product[product] = grams_by_product.get(product, 0) + item['grams']
    return grams_by_product


def day_totals(meals):
    """Підсумки за день: складає meal_totals усіх прийомів → {calories, protein, fat, carbs, cost}."""
    totals = {'calories' : 0, 'protein' : 0, 'fat' : 0, 'carbs': 0, 'cost' : 0}
    for meal_info in meals:
        add_totals(totals, meal_totals(meal_info['meal']))
    return totals


def add_cost(total, cost):
    """Додає вартість до суми. Якщо хоча б одна вартість невідома (None), невідома й сума."""
    if total is None or cost is None:
        return None
    return total + cost


def add_totals(totals, part):
    """Додає підсумки частини (прийому чи дня) до загальних підсумків."""
    for key in ('calories', 'protein', 'fat', 'carbs'):
        totals[key] += part[key]
    totals['cost'] = add_cost(totals['cost'], part['cost'])


def meal_totals(meal):
    """Підсумки одного прийому: калорії, БЖВ і вартість усіх його продуктів (cost = None, якщо якоїсь ціни нема)."""
    totals = {'calories' : 0, 'protein' : 0, 'fat' : 0, 'carbs': 0, 'cost' : 0}
    for item in meal:
        product = item['product']
        grams = item['grams']
        totals['calories'] += product.calories_for(grams)
        totals['protein'] += product.protein_for(grams)
        totals['fat'] += product.fat_for(grams)
        totals['carbs'] += product.carbs_for(grams)
        totals['cost'] = add_cost(totals['cost'], product.cost_for(grams))
    return totals


# ── Раціон зі страв

def scale_recipe(recipe, portion):
    """Продукти страви з грамами, помноженими на portion → список {product, grams}."""
    meal = []
    for ingredient in recipe.ingredients.all():
        meal.append({'product': ingredient.product, 'grams': ingredient.grams * portion})
    return meal


def recipe_totals(recipe):
    """Підсумки однієї порції страви: калорії, БЖВ і вартість усіх її продуктів → {calories, protein, fat, carbs, cost}."""
    return meal_totals(scale_recipe(recipe, 1))


def recipe_shares(recipe):
    """Які частки калорій страви дають білок, жир і вуглеводи → {protein, fat, carbs}. Масштабування їх не змінює."""
    totals = recipe_totals(recipe)
    return {
        'protein': totals['protein'] * 4 / totals['calories'],
        'fat': totals['fat'] * 9 / totals['calories'],
        'carbs': totals['carbs'] * 4 / totals['calories'],
    }


def recipe_grams(recipe):
    """Скільки важить одна порція страви (сума грамів продуктів)."""
    return sum(ingredient.grams for ingredient in recipe.ingredients.all())


def heaviness_penalty(portion_grams, limit=MAX_MEAL_GRAMS):
    """Штраф за прийом, важчий за limit грамів: 0, якщо порція нормальна."""
    return HEAVY_PENALTY * max(0.0, portion_grams - limit) / 100


# Прийом — це кортеж страв: (основна,) або (основна, салат). Салат має невелику порцію, решту калорій дає основна страва.

def meal_portions(dishes, meal_calories, facts):
    """На скільки помножити кожну страву прийому, щоб разом вийшло meal_calories → список чисел у порядку страв.
    facts[страва] — (підсумки, грами) однієї її порції."""
    main, *salads = dishes
    salad_grams = min(max(meal_calories * SALAD_GRAMS_PER_CALORIE, MIN_SALAD_GRAMS), MAX_SALAD_GRAMS)
    portions = []
    left = meal_calories
    for salad in salads:
        totals, grams = facts[salad]
        portion = min(salad_grams / grams, meal_calories * MAX_SALAD_SHARE / totals['calories'])
        portions.append(portion)
        left -= totals['calories'] * portion
    return [left / facts[main][0]['calories'], *portions]


def recipe_facts(recipe):
    """Підсумки й вага однієї порції страви → (підсумки, грами)."""
    return recipe_totals(recipe), recipe_grams(recipe)


def meal_facts(dishes, meal_calories, facts):
    """Прийом із цих страв на meal_calories → (частки калорій {protein, fat, carbs}, грами разом)."""
    portions = meal_portions(dishes, meal_calories, facts)
    shares = {
        macro: sum(facts[dish][0][macro] * portion for dish, portion in zip(dishes, portions)) * kcal / meal_calories
        for macro, kcal in (('protein', 4), ('fat', 9), ('carbs', 4))
    }
    return shares, sum(facts[dish][1] * portion for dish, portion in zip(dishes, portions))


def main_products(recipe):
    """Продукти, яких у страві помітно (від SAME_PRODUCT_SHARE її ваги): олія чи цибуля сюди не потрапляють."""
    total = recipe_grams(recipe)
    return {item.product_id for item in recipe.ingredients.all() if item.grams >= total * SAME_PRODUCT_SHARE}


def salad_pairs(mains, salads):
    """Пари (основна, салат), у яких нема того самого помітного продукту: до курки з гречкою Цезар із куркою не даємо."""
    products = {recipe: main_products(recipe) for recipe in [*mains, *salads]}
    return [(main, salad) for main in mains for salad in salads if not products[main] & products[salad]]


def shortlist(options, shares, cost, size=SHORTLIST):
    """Прийоми, серед яких перебираємо всі поєднання дня (size штук).

    Більшість — найперспективніші: самі по собі близькі до цілі, не надто важкі й не заїжджені.
    Решта — по RICHEST найбагатших на білок, на жир і на вуглеводи: страва, далека від цілі, буває якраз тим,
    що врівноважує решту дня. options — список (страви прийому, постійна оцінка); cost(страви) — штраф за різноманітність.
    """
    ranked = [dishes for dishes, _ in sorted(options, key=lambda option: option[1] + cost(option[0]))]
    chosen = ranked[:size - 3 * RICHEST]
    for macro in ('protein', 'fat', 'carbs'):
        richest = [dishes for dishes in sorted(ranked, key=lambda dishes: -shares[dishes][macro]) if dishes not in chosen]
        chosen.extend(richest[:RICHEST])
    return chosen


def salad_shortlist(options, cost, size=SALAD_SHORTLIST):
    """Найкращі пари «основна + салат»: кожна основна страва й кожен салат — не більш як у двох парах,
    інакше список зайняла б одна страва з усіма салатами."""
    chosen, uses = [], {}
    for pair, _ in sorted(options, key=lambda option: option[1] + cost(option[0])):
        if len(chosen) == size:
            break
        if all(uses.get(dish, 0) < 2 for dish in pair):
            chosen.append(pair)
            for dish in pair:
                uses[dish] = uses.get(dish, 0) + 1
    return chosen


def choose_day_recipes(shortlists, snack_slots, meal_shares, weighted, heavy, targets, previous_day, times_used, cost):
    """Вибирає страви на кожен прийом дня → кортеж прийомів, кожен — кортеж страв.

    Без перекусів перебирає всі поєднання коротких списків і бере найкраще.
    З перекусами всіх поєднань забагато (15⁵ = 760 тис. на день), тож у три кроки:
    1) основні прийоми, ніби перекуси дадуть рівно ціль на свою частку калорій;
    2) перекуси — під те, чого основним бракує;
    3) ще раз основні — під уже вибрані перекуси.

    snack_slots — номери прийомів-перекусів; meal_shares[i] — частка калорій прийому i;
    weighted[i][страви] — частки БЖВ, помножені на частку калорій прийому i (щоб день просто складати);
    heavy[i][страви] — штраф за надто важку порцію на прийомі i; cost[страви] — штраф за різноманітність;
    previous_day — страви, які були вчора.
    """
    yesterday = set(previous_day)
    main_slots = [slot for slot in range(len(shortlists)) if slot not in snack_slots]

    def best(slots, fixed):
        """Найкращі страви на прийоми slots, коли на решту вже вибрано fixed {прийом: страви}.

        Оцінка дня — кортеж: порівнюється зліва направо, тож перші правила важливіші, а менше — краще.
        Прийоми без страви ще не вибрані: ціль для решти береться пропорційно їхній частці калорій.
        Поєднань тисячі на день, тому суми для всіх прийомів, крім останнього, рахуємо один раз на весь останній список.
        """
        share = sum(meal_shares[slot] for slot in [*fixed, *slots])
        want_protein, want_fat, want_carbs = (targets[macro] * share for macro in ('protein', 'fat', 'carbs'))
        rows = [
            [(dishes, *weighted[slot][dishes], cost[dishes] + heavy[slot][dishes]) for dishes in shortlists[slot]]
            for slot in slots
        ]
        start = [(dishes, *weighted[slot][dishes], cost[dishes] + heavy[slot][dishes]) for slot, dishes in fixed.items()]
        choosing_mains = slots == main_slots
        best_rank = best_combo = None
        for first in itertools.product(*rows[:-1]):
            chosen = [*start, *first]
            recipes = [recipe for row in chosen for recipe in row[0]]
            protein, fat, carbs, extra = (sum(row[column] for row in chosen) for column in range(1, 5))
            salads = len(recipes) - len(chosen)
            mains = tuple(row[0][0] for row in first)
            for dishes, last_protein, last_fat, last_carbs, last_extra in rows[-1]:
                day = [*recipes, *dishes]
                unique = set(day)
                rank = (
                    len(day) - len(unique) + max(0, salads + len(dishes) - 2),           # страва двічі за день або два салати
                    len(yesterday & unique),                                             # страви, які були вчора
                    times_used.get((*mains, dishes[0]), 0) if choosing_mains else 0,     # такі самі основні страви вже були
                    abs(protein + last_protein - want_protein) + abs(fat + last_fat - want_fat)
                    + abs(carbs + last_carbs - want_carbs) + extra + last_extra,         # промах БЖВ + різноманітність + вага
                )
                if best_rank is None or rank < best_rank:
                    best_rank, best_combo = rank, (*(row[0] for row in first), dishes)
        return {**fixed, **dict(zip(slots, best_combo))}

    day = best(main_slots, {})
    if snack_slots:
        day = best(snack_slots, day)
        day = best(main_slots, {slot: day[slot] for slot in snack_slots})
    return tuple(day[slot] for slot in range(len(shortlists)))


def build_meal(name, meal_calories, dishes):
    """Прийом зі страв, порції яких разом дають meal_calories.
    dishes — страви по одній; meal — усі продукти прийому разом (для підсумків і списку покупок)."""
    portions = meal_portions(dishes, meal_calories, {dish: recipe_facts(dish) for dish in dishes})
    parts = [
        {'recipe': recipe, 'recipe_name': recipe.name, 'meal': scale_recipe(recipe, portion)}
        for recipe, portion in zip(dishes, portions)
    ]
    return {
        'name': name,
        'calories': meal_calories,
        'recipe_name': dishes[0].name,
        'dishes': parts,
        'meal': [item for part in parts for item in part['meal']],
    }


def build_recipe_day(day_dishes, day_calories, schedule=DAY_PERCENTAGE):
    """Будує день зі страв: порції підганяє під калорії прийомів → список прийомів. day_dishes — страви кожного прийому."""
    return [
        build_meal(name, meal_calories, dishes)
        for (name, meal_calories), dishes in zip(split_calories(day_calories, schedule).items(), day_dishes)
    ]


def meal_at(days, day_index, meal_index):
    """Прийом за номером дня й прийому; None, якщо такого нема."""
    if 0 <= day_index < len(days) and 0 <= meal_index < len(days[day_index]['day']):
        return days[day_index]['day'][meal_index]
    return None


def swap_meal(days, day_index, meal_index, recipe):
    """Ставить іншу страву в один прийом: салат стає на місце салату (або додається), решта — на місце основної страви.
    Калорії прийому не міняються. Повертає False і нічого не змінює, якщо прийому нема або страва на нього не годиться."""
    meal_info = meal_at(days, day_index, meal_index)
    if meal_info is None or recipe_totals(recipe)['calories'] <= 0 or not recipe.fits_meal(meal_info['name']):
        return False
    main, *salads = [dish['recipe'] for dish in meal_info['dishes']]
    dishes = (main, recipe) if recipe.is_salad and not main.is_salad else (recipe, *salads)
    meal_info.update(build_meal(meal_info['name'], meal_info['calories'], dishes))
    return True


def remove_salad(days, day_index, meal_index):
    """Прибирає салат із прийому: основна страва дає всі його калорії. False, якщо салату там нема."""
    meal_info = meal_at(days, day_index, meal_index)
    if meal_info is None or len(meal_info['dishes']) < 2:
        return False
    meal_info.update(build_meal(meal_info['name'], meal_info['calories'], (meal_info['dishes'][0]['recipe'],)))
    return True


def build_recipe_period(recipes, days_count, day_calories, protein_pct, fat_pct, carbs_pct, variant=0, liked=frozenset()):
    """Будує раціон зі страв на days_count днів → список днів {name, day}. Кидає ValueError, якщо ціль чи страви не годяться.
    liked — id продуктів, які людина любить: страви з ними беремо охочіше."""
    check_day_targets(day_calories, protein_pct, fat_pct, carbs_pct)

    # страву без калорій не масштабувати, тому беремо лише ті, де вони є
    facts = {recipe: recipe_facts(recipe) for recipe in recipes}
    facts = {recipe: fact for recipe, fact in facts.items() if fact[0]['calories'] > 0}
    if not facts:
        raise ValueError(NO_RECIPES_MESSAGE)

    schedule = day_schedule(day_calories)
    if not any(recipe.fits_meal('Перекус') for recipe in facts):
        schedule = DAY_PERCENTAGE     # перекусів у базі ще нема (скажімо, каталог не завантажили) — лишаємо три прийоми
    snack_slots = {slot for slot, name in enumerate(schedule) if name in SNACKS}

    # Усе, що не міняється від дня до дня, рахуємо один раз: частки БЖВ на прийом, штраф за вагу, близькість до цілі
    targets = {'protein': protein_pct, 'fat': fat_pct, 'carbs': carbs_pct}
    meal_shares = list(schedule.values())
    shares, weighted, heavy, options, pair_options = [], [], [], [], []
    for slot, (meal_name, calories) in enumerate(split_calories(day_calories, schedule).items()):
        fitting = [recipe for recipe in facts if recipe.fits_meal(meal_name)]
        if not fitting:
            raise ValueError(f"Немає страви на прийом «{meal_name}». Додай її в адмінці.")
        salads = [recipe for recipe in fitting if recipe.is_salad]
        mains = [recipe for recipe in fitting if not recipe.is_salad]
        if not mains:                 # самі салати в базі — тоді хоч вони
            mains, salads = salads, []
        singles = [(recipe,) for recipe in mains]
        pairs = salad_pairs(mains, salads)
        known = {dishes: meal_facts(dishes, calories, facts) for dishes in singles + pairs}

        # надто важкі прийоми не пропонуємо; якщо легких страв замало, беремо найлегші:
        # краще важка порція, ніж раціон без вибору
        soft, hard = (MAX_SNACK_GRAMS, HARD_SNACK_GRAMS) if slot in snack_slots else (MAX_MEAL_GRAMS, HARD_MEAL_GRAMS)
        light = [dishes for dishes in singles if known[dishes][1] <= hard]
        if len(light) < MIN_CHOICE:
            light = sorted(singles, key=lambda dishes: known[dishes][1])[:MIN_CHOICE]
        light_pairs = [dishes for dishes in pairs if known[dishes][1] <= hard]

        slot_shares = {dishes: known[dishes][0] for dishes in light + light_pairs}
        slot_heavy = {dishes: heaviness_penalty(known[dishes][1], soft) for dishes in light + light_pairs}

        def scored(some):
            """Страви прийому з постійною оцінкою: промах БЖВ і зайва вага."""
            return [(dishes, sum(abs(slot_shares[dishes][macro] - target) for macro, target in targets.items())
                     + slot_heavy[dishes]) for dishes in some]

        shares.append(slot_shares)
        heavy.append(slot_heavy)
        weighted.append({
            dishes: tuple(meal_shares[slot] * part[macro] for macro in ('protein', 'fat', 'carbs'))
            for dishes, part in slot_shares.items()
        })
        options.append(scored(light))
        pair_options.append(scored(light_pairs))

    days = []
    # «Скласти заново»: кожен варіант трохи по-своєму зсуває оцінки страв. Той самий номер дає те саме меню.
    jitter = {}
    if variant:
        generator = random.Random(variant)
        jitter = {recipe: generator.uniform(0, VARIANT_JITTER) for recipe in sorted(facts, key=lambda recipe: recipe.pk)}

    bonus = {
        recipe: LIKE_BONUS for recipe in facts
        if any(ingredient.product_id in liked for ingredient in recipe.ingredients.all())
    }

    previous_day = ()
    times_used = {}    # скільки разів було кожне поєднання основних страв (без перекусів і салатів)
    dish_uses = {}     # скільки разів була кожна страва

    def variety_cost(dishes):
        """Штраф за те, що страви вже були, і зсув варіанта; за улюблені продукти штраф менший."""
        return sum(VARIETY_PENALTY * dish_uses.get(dish, 0) + jitter.get(dish, 0) - bonus.get(dish, 0) for dish in dishes)

    for i in range(days_count):
        shortlists = [
            shortlist(options[slot], shares[slot], variety_cost, SNACK_SHORTLIST if slot in snack_slots else SHORTLIST)
            + salad_shortlist(pair_options[slot], variety_cost)
            for slot in range(len(schedule))
        ]
        cost = {dishes: variety_cost(dishes) for slot_list in shortlists for dishes in slot_list}
        day_dishes = choose_day_recipes(
            shortlists, snack_slots, meal_shares, weighted, heavy, targets, previous_day, times_used, cost,
        )
        main = tuple(dishes[0] for slot, dishes in enumerate(day_dishes) if slot not in snack_slots)
        times_used[main] = times_used.get(main, 0) + 1
        previous_day = [dish for dishes in day_dishes for dish in dishes]
        for recipe in previous_day:
            dish_uses[recipe] = dish_uses.get(recipe, 0) + 1
        days.append({'name': day_name(i, days_count), 'day': build_recipe_day(day_dishes, day_calories, schedule)})
    return days
