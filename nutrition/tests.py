import io
import os
import re
import json
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import requests
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.conf import settings
from django.core import mail
from django.db import connection as database
from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import checks, energy, food, login_limits, pwa_views, silpo, views
from .models import (
    MEAL_FLAGS, STEP_AHEAD, STEP_AMOUNT, BoughtList, DailyNorm, MealPlan, PlanItem, Product, Profile, Recipe, RecipeIngredient, SilpoClient,
)
from . import planner, plans
from .management.commands.backup_db import backup_database
from .management.commands.load_catalog import CATALOG_PATH, load_catalog
from .planner import (
    DAY_PERCENTAGE, NO_RECIPES_MESSAGE, build_recipe_period, day_totals, meal_totals, period_totals,
)


def fake_response(data, status=200, content_type='application/json'):
    """Справжня відповідь requests, але без мережі: тести ніколи не звертаються до «Сільпо»."""
    response = requests.Response()
    response.status_code = status
    response.headers['Content-Type'] = content_type
    response._content = data if isinstance(data, bytes) else json.dumps(data).encode()
    return response


TOKENS = {'access_token': 'access-secret', 'refresh_token': 'refresh-secret', 'expires_in': 3600}


def make_account(email='cook@example.com', password='Smachnyi-borshch-42'):
    """Користувач для тестів: пошта лежить і в username, як після реєстрації."""
    return get_user_model().objects.create_user(username=email, email=email, password=password)


class SilpoLoginTests(TestCase):
    """Вхід: кнопка, повернення із «Сільпо» і вихід."""

    def setUp(self):
        """Підміняє мережу й додає страву, щоб головна сторінка показувала результат."""
        patcher = patch('nutrition.silpo.requests.post')
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        self.post.side_effect = self.answer

        product = Product.objects.create(name='гречка', price=7, calories=343, proteins=13, fats=3.4, carbs=72)
        recipe = Recipe.objects.create(name='Гречка')
        RecipeIngredient.objects.create(recipe=recipe, product=product, grams=100)

    def answer(self, url, **kwargs):
        """Відповідає замість сервера «Сільпо»."""
        if url == silpo.REGISTER_URL:
            return fake_response({'client_id': 'client-1'})
        return fake_response(TOKENS)

    def requests_to(self, url):
        """Усі запити, які застосунок надіслав на цю адресу."""
        return [call for call in self.post.call_args_list if call.args[0] == url]

    def start_login(self, next_url='/?period=week'):
        """Натискає кнопку входу → параметри адреси, на яку застосунок перекидає людину."""
        response = self.client.post(reverse('silpo_login'), {'next': next_url})
        self.assertEqual(response.status_code, 302)
        location = urlparse(response['Location'])
        self.assertEqual(f'{location.scheme}://{location.netloc}{location.path}', silpo.AUTHORIZE_URL)
        return {key: values[0] for key, values in parse_qs(location.query).items()}

    def test_login_sends_person_to_silpo_with_pkce(self):
        params = self.start_login()
        verifier = self.client.session[silpo.LOGIN_KEY]['verifier']
        self.assertEqual(params['response_type'], 'code')
        self.assertEqual(params['client_id'], 'client-1')
        self.assertEqual(params['redirect_uri'], 'http://testserver/silpo/callback/')
        self.assertEqual(params['code_challenge_method'], 'S256')
        self.assertEqual(params['code_challenge'], silpo.code_challenge(verifier))
        self.assertEqual(params['resource'], silpo.MCP_URL)
        self.assertNotIn(verifier, params.values())

    def test_app_registers_once_per_redirect_address(self):
        self.start_login()
        self.start_login()
        self.assertEqual(len(self.requests_to(silpo.REGISTER_URL)), 1)
        self.assertEqual(SilpoClient.objects.count(), 1)

    def test_login_button_needs_post(self):
        self.assertEqual(self.client.get(reverse('silpo_login')).status_code, 405)
        self.assertEqual(self.client.get(reverse('silpo_logout')).status_code, 405)

    def test_callback_keeps_tokens_on_server_and_returns_to_page(self):
        params = self.start_login()
        verifier = self.client.session[silpo.LOGIN_KEY]['verifier']
        response = self.client.get(reverse('silpo_callback'), {
            'code': 'code-1', 'state': params['state'], 'iss': silpo.ISSUER,
        })
        self.assertRedirects(response, '/?period=week', fetch_redirect_response=False)

        sent = self.requests_to(silpo.TOKEN_URL)[0].kwargs['data']
        self.assertEqual(sent['code'], 'code-1')
        self.assertEqual(sent['code_verifier'], verifier)

        self.assertEqual(self.client.session[silpo.TOKENS_KEY]['access_token'], 'access-secret')
        self.assertNotIn(silpo.LOGIN_KEY, self.client.session)
        for cookie in response.cookies.values():
            self.assertNotIn('secret', cookie.value)

        page = self.client.get('/').content.decode()
        self.assertIn('«Сільпо» підключено', page)
        self.assertNotIn('access-secret', page)

    def test_wrong_state_is_rejected_without_asking_for_tokens(self):
        for state in ['wrong', 'неправильний', '']:
            with self.subTest(state=state):
                self.start_login()
                response = self.client.get(reverse('silpo_callback'), {'code': 'code-1', 'state': state})
                self.assertRedirects(response, '/', fetch_redirect_response=False)
                self.assertNotIn(silpo.TOKENS_KEY, self.client.session)
        self.assertEqual(self.requests_to(silpo.TOKEN_URL), [])

    def test_wrong_issuer_is_rejected(self):
        params = self.start_login()
        self.client.get(reverse('silpo_callback'), {
            'code': 'code-1', 'state': params['state'], 'iss': 'https://evil.example',
        })
        self.assertNotIn(silpo.TOKENS_KEY, self.client.session)
        self.assertEqual(self.requests_to(silpo.TOKEN_URL), [])

    def test_state_works_only_once(self):
        params = self.start_login()
        query = {'code': 'code-1', 'state': params['state']}
        self.client.get(reverse('silpo_callback'), query)
        self.client.get(reverse('silpo_callback'), query)
        self.assertEqual(len(self.requests_to(silpo.TOKEN_URL)), 1)

    def test_callback_without_started_login_is_rejected(self):
        response = self.client.get(reverse('silpo_callback'), {'code': 'code-1', 'state': 'x'})
        self.assertRedirects(response, '/', fetch_redirect_response=False)
        self.assertEqual(self.requests_to(silpo.TOKEN_URL), [])

    def test_cancelled_login_shows_message(self):
        params = self.start_login()
        response = self.client.get(reverse('silpo_callback'), {'error': 'access_denied', 'state': params['state']}, follow=True)
        self.assertContains(response, silpo.LOGIN_CANCELLED_MESSAGE)
        self.assertNotIn(silpo.TOKENS_KEY, self.client.session)

    def test_rejected_code_shows_message(self):
        params = self.start_login()
        self.post.side_effect = lambda url, **kwargs: fake_response({'error': 'invalid_grant'}, status=400)
        response = self.client.get(reverse('silpo_callback'), {'code': 'bad', 'state': params['state']}, follow=True)
        self.assertContains(response, silpo.LOGIN_FAILED_MESSAGE)

    def test_foreign_next_address_is_ignored(self):
        for next_url in ['https://evil.example/', '//evil.example/', 'javascript:alert(1)']:
            with self.subTest(next_url=next_url):
                params = self.start_login(next_url)
                response = self.client.get(reverse('silpo_callback'), {'code': 'code-1', 'state': params['state']})
                self.assertRedirects(response, '/', fetch_redirect_response=False)

    def test_silpo_down_shows_message_instead_of_error_page(self):
        self.post.side_effect = requests.ConnectionError()
        response = self.client.post(reverse('silpo_login'), {'next': '/'}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, silpo.UNAVAILABLE_MESSAGE)

    def test_logout_forgets_tokens_even_if_silpo_is_down(self):
        params = self.start_login()
        self.client.get(reverse('silpo_callback'), {'code': 'code-1', 'state': params['state']})
        self.post.side_effect = requests.ConnectionError()
        response = self.client.post(reverse('silpo_logout'), {'next': '/?period=week'})
        self.assertRedirects(response, '/?period=week', fetch_redirect_response=False)
        self.assertNotIn(silpo.TOKENS_KEY, self.client.session)
        self.assertContains(self.client.get('/'), 'Увійти через «Сільпо»')


class SilpoTokenTests(SimpleTestCase):
    """Оновлення токена."""

    def session(self, expires_in):
        """Сесія з токенами, що закінчуються через expires_in секунд."""
        session = {}
        silpo.save_tokens(session, {**TOKENS, 'expires_in': expires_in}, 'client-1')
        return session

    @patch('nutrition.silpo.requests.post')
    def test_fresh_token_is_used_without_network(self, post):
        self.assertEqual(silpo.access_token(self.session(3600)), 'access-secret')
        post.assert_not_called()

    @patch('nutrition.silpo.requests.post')
    def test_expiring_token_is_refreshed(self, post):
        post.return_value = fake_response({'access_token': 'new-access', 'expires_in': 3600})
        session = self.session(10)
        self.assertEqual(silpo.access_token(session), 'new-access')
        self.assertEqual(post.call_args.kwargs['data']['grant_type'], 'refresh_token')
        self.assertEqual(session[silpo.TOKENS_KEY]['refresh_token'], 'refresh-secret')

    @patch('nutrition.silpo.requests.post')
    def test_rejected_refresh_asks_to_log_in_again(self, post):
        post.return_value = fake_response({'error': 'invalid_grant'}, status=400)
        session = self.session(10)
        with self.assertRaises(silpo.SilpoLoginRequired):
            silpo.access_token(session)
        self.assertNotIn(silpo.TOKENS_KEY, session)

    @patch('nutrition.silpo.requests.post')
    def test_network_failure_keeps_login(self, post):
        post.side_effect = requests.ConnectionError()
        session = self.session(10)
        with self.assertRaises(silpo.SilpoError) as caught:
            silpo.access_token(session)
        self.assertNotIsInstance(caught.exception, silpo.SilpoLoginRequired)
        self.assertIn(silpo.TOKENS_KEY, session)

    def test_no_login_asks_to_log_in(self):
        with self.assertRaises(silpo.SilpoLoginRequired):
            silpo.access_token({})


class RecipeDataMixin:
    """Страви для тестів двигуна: білкові, жирні й вуглеводні, щоб було з чого вибирати."""

    def make_recipes(self):
        """Шість страв по 400 ккал із різним БЖВ; одна лише на сніданок."""
        protein = Product.objects.create(name='білок', calories=400, proteins=100, fats=0, carbs=0)
        fat = Product.objects.create(name='жир', calories=900, proteins=0, fats=100, carbs=0)
        carb = Product.objects.create(name='вуглеводи', calories=400, proteins=0, fats=0, carbs=100)
        self.products = {'protein': protein, 'fat': fat, 'carb': carb}
        mixes = {
            'Страва А': (40, 15, 50), 'Страва Б': (30, 20, 40), 'Страва В': (20, 25, 30),
            'Страва Г': (50, 10, 40), 'Страва Д': (25, 15, 60),
        }
        for name, (protein_grams, fat_grams, carb_grams) in mixes.items():
            self.make_recipe(name, protein_grams, fat_grams, carb_grams)
        self.make_recipe('Сніданкова', 30, 15, 40, for_lunch=False, for_dinner=False)

    def make_recipe(self, name, protein_grams, fat_grams, carb_grams, **flags):
        """Страва з трьох продуктів із вказаними грамами."""
        recipe = Recipe.objects.create(name=name, **flags)
        RecipeIngredient.objects.create(recipe=recipe, product=self.products['protein'], grams=protein_grams)
        RecipeIngredient.objects.create(recipe=recipe, product=self.products['fat'], grams=fat_grams)
        RecipeIngredient.objects.create(recipe=recipe, product=self.products['carb'], grams=carb_grams)
        return recipe

    def build(self, days_count=7, calories=2000):
        """Раціон на days_count днів із ціллю 30/30/40."""
        recipes = Recipe.objects.prefetch_related('ingredients__product')
        return build_recipe_period(recipes, days_count, calories, 0.3, 0.3, 0.4)


def menu(day_info):
    """Назви страв одного дня."""
    return [meal['recipe_name'] for meal in day_info['day']]


class RecipeEngineTests(RecipeDataMixin, TestCase):
    """Правила підбору страв."""

    def setUp(self):
        """Шість страв у базі."""
        self.make_recipes()

    def test_every_meal_matches_its_calories(self):
        for day_info in self.build(days_count=3):
            self.assertEqual([meal['name'] for meal in day_info['day']], list(DAY_PERCENTAGE))
            for meal in day_info['day']:
                self.assertAlmostEqual(meal_totals(meal['meal'])['calories'], meal['calories'])
            self.assertAlmostEqual(day_totals(day_info['day'])['calories'], 2000)

    def test_portions_scale_to_calories(self):
        small = self.build(days_count=1, calories=1200)[0]['day']
        large = self.build(days_count=1, calories=2400)[0]['day']
        self.assertEqual(menu({'day': small}), menu({'day': large}))
        self.assertAlmostEqual(large[0]['meal'][0]['grams'], small[0]['meal'][0]['grams'] * 2)

    def test_no_dish_repeats_in_a_day_or_from_yesterday(self):
        days = self.build(days_count=7)
        for index, day_info in enumerate(days):
            names = menu(day_info)
            self.assertEqual(len(set(names)), 3)
            if index:
                self.assertFalse(set(names) & set(menu(days[index - 1])))

    def test_breakfast_only_dish_stays_at_breakfast(self):
        for day_info in self.build(days_count=14):
            self.assertNotIn('Сніданкова', menu(day_info)[1:])

    def test_same_request_gives_same_plan(self):
        self.assertEqual([menu(day) for day in self.build()], [menu(day) for day in self.build()])

    def test_week_uses_many_dishes(self):
        names = [name for day in self.build(days_count=7) for name in menu(day)]
        self.assertEqual(len(set(names)), 6)

    def test_one_dish_still_builds_a_plan(self):
        Recipe.objects.exclude(name='Страва А').delete()
        self.assertEqual(menu(self.build(days_count=1)[0]), ['Страва А'] * 3)

    def test_dish_without_calories_is_skipped(self):
        Recipe.objects.create(name='Порожня')
        for day_info in self.build(days_count=7):
            self.assertNotIn('Порожня', menu(day_info))

    def test_no_dishes_gives_clear_message(self):
        Recipe.objects.all().delete()
        with self.assertRaisesMessage(ValueError, NO_RECIPES_MESSAGE):
            self.build()

    def test_meal_without_dish_gives_clear_message(self):
        Recipe.objects.update(for_dinner=False)
        with self.assertRaisesMessage(ValueError, 'Немає страви на прийом «Вечеря»'):
            self.build()


class SwapTests(RecipeDataMixin, TestCase):
    """Заміна страви в одному прийомі."""

    def setUp(self):
        """Шість страв у базі."""
        self.make_recipes()

    def recipe(self, name):
        """Страва за назвою."""
        return Recipe.objects.get(name=name)

    def page(self, **params):
        """Головна сторінка з параметрами → HTML."""
        return self.client.get('/', params).content.decode()

    def first_dinner(self):
        """Яка страва стоїть на вечерю першого дня тижня без замін."""
        from nutrition.views import build_plan_days, read_choices
        return build_plan_days(read_choices({'period': 'week'}))[0]['day'][2]['recipe_name']

    def test_parse_and_format_swaps(self):
        from nutrition.views import format_swaps, parse_swaps
        self.assertEqual(parse_swaps('0.1.12,2.0.5'), {(0, 1): 12, (2, 0): 5})
        self.assertEqual(parse_swaps('bad,1.2,1.2.x,-1.0.3,0.0.²,' + '9' * 20 + '.0.1'), {})
        self.assertEqual(parse_swaps('0.1.3,0.1.4'), {(0, 1): 4})
        self.assertEqual(parse_swaps(None), {})
        self.assertEqual(format_swaps({(2, 0): 5, (0, 1): 12}), '0.1.12,2.0.5')

    def test_swap_replaces_dish_and_keeps_meal_calories(self):
        other = 'Страва А' if self.first_dinner() != 'Страва А' else 'Страва Б'
        from nutrition.views import build_plan_days, read_choices
        days = build_plan_days(read_choices({'period': 'week', 'swaps': f'0.2.{self.recipe(other).pk}'}))
        dinner = days[0]['day'][2]
        self.assertEqual(dinner['recipe_name'], other)
        self.assertAlmostEqual(meal_totals(dinner['meal'])['calories'], dinner['calories'])

    def test_swap_that_does_not_fit_the_meal_is_ignored(self):
        from nutrition.views import build_plan_days, read_choices
        breakfast_only = self.recipe('Сніданкова').pk
        days = build_plan_days(read_choices({'period': 'week', 'swaps': f'0.2.{breakfast_only},0.9.{breakfast_only},99.0.1,0.0.999999'}))
        self.assertEqual(days[0]['day'][2]['recipe_name'], self.first_dinner())

    def test_page_offers_only_fitting_dishes_and_links_keep_the_plan(self):
        html = self.page(period='week', meal=2)
        self.assertIn('Замінити страву', html)
        swap_links = re.findall(r'class="swap-option" href="([^"]+)"', html)
        self.assertTrue(swap_links)
        self.assertFalse(any(f'.{self.recipe("Сніданкова").pk}' in link.split('swaps=')[1].split('&amp;')[0][-6:] for link in swap_links if 'swaps=0.2.' in link))
        self.assertTrue(all('period=week' in link for link in swap_links))

    def test_search_text_has_name_and_products_in_lower_case(self):
        from nutrition.views import search_text
        recipe = Recipe.objects.prefetch_related('ingredients__product').get(name='Страва А')
        self.assertEqual(search_text(recipe), 'страва а білок жир вуглеводи')
        recipe.name = 'Олів’є'
        self.assertTrue(search_text(recipe).startswith("олів'є "))

    def test_swap_menu_has_search_field_and_search_text_on_each_dish(self):
        html = self.page(period='week', meal=2)
        self.assertIn('class="swap-search"', html)
        self.assertIn("nutrition/swap.js", html)
        items = re.findall(r'<li data-search="([^"]+)"><a class="swap-option"', html)
        self.assertEqual(len(items), len(re.findall(r'class="swap-option"', html)))
        self.assertTrue(all(item.endswith(' білок жир вуглеводи') for item in items))

    def test_swap_shows_on_page_with_reset_link_and_reaches_shopping_and_save(self):
        other = 'Страва А' if self.first_dinner() != 'Страва А' else 'Страва Б'
        swaps = f'0.2.{self.recipe(other).pk}'
        html = self.page(period='week', swaps=swaps, meal=2)
        self.assertIn(f'<h2 class="panel-title">{other}</h2>', html)
        self.assertIn('Повернути страву, яку підібрав застосунок', html)
        self.assertIn(f'swaps={swaps.replace(".", ".")}', html)

        self.client.force_login(make_account())
        self.client.post(reverse('plan_save'), {'query': f'period=week&swaps={swaps}', 'name': 'Із заміною'})
        plan = MealPlan.objects.get(name='Із заміною')
        self.assertIn(other, set(plan.items.filter(day_number=0, meal_number=2).values_list('recipe_name', flat=True)))

    def test_dishes_already_in_the_day_are_not_offered(self):
        html = self.page(period='week', meal=0)
        dishes_today = re.findall(r'<span class="meal-dish">([^<]+)</span>', html)[:3]
        offered = set(re.findall(r'<span class="swap-name">([^<]+)</span>', html))
        self.assertTrue(offered)
        self.assertFalse(offered & set(dishes_today))

    def test_phone_cards_fold_out_with_composition(self):
        html = self.page(period='week', meal=1)
        self.assertEqual(html.count('<details class="meal-fold"'), 3)
        self.assertEqual(html.count('<details class="meal-fold" open>'), 1)


class BoughtTests(RecipeDataMixin, TestCase):
    """Галочки «куплено» у списку покупок."""

    def setUp(self):
        """Страви в базі й ключ списку для тижня."""
        self.make_recipes()
        self.key = 'q:period=week'

    def check(self, product, bought=True, key=None, **extra):
        """Ставить або знімає галочку так, як це робить форма."""
        data = {'list_key': key or self.key, 'product': product.pk, 'bought': '1' if bought else '0', 'next': '/shopping/?period=week'}
        return self.client.post(reverse('shopping_check'), data, **extra)

    def test_list_starts_unchecked(self):
        html = self.client.get('/shopping/', {'period': 'week'}).content.decode()
        self.assertIn('Куплено <span data-bought-count>0</span> із 3', html)
        self.assertEqual(html.count('aria-pressed="false"'), 3)

    def test_check_and_uncheck_without_javascript(self):
        response = self.check(self.products['protein'])
        self.assertRedirects(response, '/shopping/?period=week', fetch_redirect_response=False)
        html = self.client.get('/shopping/', {'period': 'week'}).content.decode()
        self.assertIn('Куплено <span data-bought-count>1</span> із 3', html)
        self.assertIn('class="is-bought"', html)
        self.check(self.products['protein'], bought=False)
        self.assertIn('data-bought-count>0<', self.client.get('/shopping/', {'period': 'week'}).content.decode())

    def test_javascript_request_gets_json(self):
        response = self.check(self.products['fat'], HTTP_X_REQUESTED_WITH='fetch')
        self.assertEqual(response.json(), {'ok': True})
        self.assertEqual(self.client.session['bought'][self.key], [self.products['fat'].pk])

    def test_several_products_in_one_request(self):
        """Так shopping.js відправляє галочки, поставлені без інтернету."""
        ids = [self.products['protein'].pk, self.products['fat'].pk]
        data = {'list_key': self.key, 'product': ids, 'bought': '1'}
        response = self.client.post(reverse('shopping_check'), data, HTTP_X_REQUESTED_WITH='fetch')
        self.assertEqual(response.json(), {'ok': True})
        self.assertEqual(self.client.session['bought'][self.key], sorted(ids))
        self.client.post(reverse('shopping_check'), {**data, 'product': ids[:1], 'bought': '0'})
        self.assertEqual(self.client.session['bought'][self.key], ids[1:])

    def test_one_request_marks_limited_number_of_products(self):
        data = {'list_key': self.key, 'product': [str(i) for i in range(1, 501)], 'bought': '1'}
        self.client.post(reverse('shopping_check'), data)
        self.assertEqual(len(self.client.session['bought'][self.key]), views.MAX_CHECK_PRODUCTS)

    def test_list_tells_script_its_key_and_owner(self):
        html = self.client.get('/shopping/', {'period': 'week'}).content.decode()
        self.assertIn(f'data-list-key="{self.key}" data-owner="guest"', html)
        self.assertIn(f'data-product="{self.products["protein"].pk}"', html)
        account = make_account()
        self.client.force_login(account)
        html = self.client.get('/shopping/', {'period': 'week'}).content.decode()
        self.assertIn(f'data-owner="{account.pk}"', html)

    def test_each_plan_has_its_own_list(self):
        self.check(self.products['protein'])
        self.assertIn('data-bought-count>0<', self.client.get('/shopping/', {'period': 'day'}).content.decode())
        self.assertIn('data-bought-count>1<', self.client.get('/shopping/', {'period': 'week'}).content.decode())

    def test_reset_clears_the_list(self):
        self.check(self.products['protein'])
        self.check(self.products['fat'])
        self.client.post(reverse('shopping_check'), {'list_key': self.key, 'reset': '1', 'next': '/'})
        self.assertNotIn(self.key, self.client.session['bought'])

    def test_bad_input_is_ignored(self):
        for data in [
            {'list_key': 'evil', 'product': '1', 'bought': '1'},
            {'list_key': 'plan:abc', 'product': '1', 'bought': '1'},
            {'list_key': 'q:' + 'x' * 1000, 'product': '1', 'bought': '1'},
            {'list_key': self.key, 'product': '²', 'bought': '1'},
            {'list_key': self.key, 'product': '9' * 40, 'bought': '1'},
        ]:
            with self.subTest(data=data):
                response = self.client.post(reverse('shopping_check'), {**data, 'next': 'https://evil.example/'})
                self.assertRedirects(response, '/', fetch_redirect_response=False)
        self.assertEqual(self.client.session.get('bought', {}), {})

    def test_only_recent_lists_are_kept(self):
        for index in range(15):
            self.check(self.products['protein'], key=f'q:calories={1000 + index}')
        lists = self.client.session['bought']
        self.assertEqual(len(lists), 10)
        self.assertIn('q:calories=1014', lists)
        self.assertNotIn('q:calories=1000', lists)

    def test_needs_post_and_csrf(self):
        self.assertEqual(self.client.get(reverse('shopping_check')).status_code, 405)
        guarded = self.client_class(enforce_csrf_checks=True)
        self.assertEqual(guarded.post(reverse('shopping_check'), {'list_key': self.key}).status_code, 403)

    def test_saved_plan_has_its_own_checks(self):
        self.client.force_login(make_account())
        self.client.post(reverse('plan_save'), {'query': 'period=week', 'name': 'Мій'})
        plan = MealPlan.objects.get(name='Мій')
        self.check(self.products['carb'], key=f'plan:{plan.pk}')
        html = self.client.get(reverse('plan_detail', args=[plan.pk])).content.decode()
        self.assertIn('data-bought-count>1<', html)
        self.assertIn('data-bought-count>0<', self.client.get('/shopping/', {'period': 'week'}).content.decode())


class VariantTests(RecipeDataMixin, TestCase):
    """«Скласти заново»: інший варіант меню з тими самими цілями."""

    def setUp(self):
        """Шість страв у базі."""
        self.make_recipes()

    def week(self, variant):
        """Меню тижня для варіанта → список назв страв по днях."""
        recipes = Recipe.objects.prefetch_related('ingredients__product')
        days = build_recipe_period(recipes, 7, 2000, 0.3, 0.3, 0.4, variant)
        return days, [menu(day) for day in days]

    def test_first_variant_is_the_usual_menu(self):
        self.assertEqual(self.week(0)[1], [menu(day) for day in self.build()])

    def test_variants_differ_but_each_is_stable(self):
        first = self.week(0)[1]
        self.assertTrue(any(self.week(variant)[1] != first for variant in range(1, 6)))
        self.assertEqual(self.week(3)[1], self.week(3)[1])

    def test_variant_keeps_the_rules(self):
        days, names = self.week(4)
        for index, day_names in enumerate(names):
            self.assertEqual(len(set(day_names)), 3)
            self.assertNotIn('Сніданкова', day_names[1:])
            if index:
                self.assertFalse(set(day_names) & set(names[index - 1]))
            self.assertAlmostEqual(day_totals(days[index]['day'])['calories'], 2000)

    def test_page_offers_next_variant_and_drops_swaps(self):
        html = self.client.get('/', {'period': 'week', 'swaps': '0.1.1'}).content.decode()
        self.assertIn('Скласти заново', html)
        link = re.search(r'<a class="btn btn-dark" href="([^"]+)">\s*<svg', html).group(1).replace('&amp;', '&')
        self.assertIn('variant=1', link)
        self.assertNotIn('swaps=', link)
        self.assertNotIn('Варіант меню', html)

        html = self.client.get('/', {'period': 'week', 'variant': '2'}).content.decode()
        self.assertIn('Варіант меню № 3', html)
        self.assertIn('variant=3', html)

    def test_variant_reaches_shopping_and_save(self):
        html = self.client.get('/', {'period': 'week', 'variant': '4'}).content.decode()
        self.assertIn('/shopping/?period=week&amp;variant=4', html)
        self.client.force_login(make_account())
        self.client.post(reverse('plan_save'), {'query': 'period=week&variant=4', 'name': 'Варіант'})
        plan = MealPlan.objects.get(name='Варіант')
        saved = [name for day in range(7) for name in dict.fromkeys(
            plan.items.filter(day_number=day).order_by('meal_number', 'id').values_list('recipe_name', flat=True))]
        self.assertEqual(saved, [name for day in self.week(4)[1] for name in day])

    def test_bad_variant_values(self):
        from nutrition.views import read_choices
        for raw, expected in [('abc', 0), ('-5', 0), ('²', 0), ('9' * 40, 999999), ('1e400', 0), ('7', 7)]:
            with self.subTest(raw=raw):
                self.assertEqual(read_choices({'variant': raw})['variant'], expected)
                self.assertEqual(self.client.get('/', {'variant': raw}).status_code, 200)


class NoPricesTests(RecipeDataMixin, TestCase):
    """Стандартний варіант: продукти без цін."""

    def setUp(self):
        """Страви, у продуктів яких цін немає."""
        self.make_recipes()

    def test_totals_have_no_cost(self):
        days = self.build(days_count=2)
        self.assertIsNone(meal_totals(days[0]['day'][0]['meal'])['cost'])
        self.assertIsNone(day_totals(days[0]['day'])['cost'])
        self.assertIsNone(period_totals(days)['cost'])
        self.assertAlmostEqual(period_totals(days)['calories'], 4000)

    def test_one_missing_price_hides_the_whole_cost(self):
        self.products['protein'].price = 10
        self.products['protein'].save()
        days = self.build(days_count=1)
        self.assertIsNone(day_totals(days[0]['day'])['cost'])

    def test_all_prices_known_shows_cost(self):
        for product in self.products.values():
            product.price = 10
            product.save()
        cost = day_totals(self.build(days_count=1)[0]['day'])['cost']
        self.assertGreater(cost, 0)
        self.assertContains(self.client.get('/'), 'Вартість дня')

    def test_pages_work_without_prices_and_show_no_cost(self):
        for url in ['/', '/?period=week', '/?period=custom&days=31']:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, 'Вартість')
                self.assertNotContains(response, 'грн')
                self.assertContains(response, 'Список покупок')

    def test_saved_plan_without_prices(self):
        self.client.force_login(make_account())
        response = self.client.post(reverse('plan_save'), {'query': 'period=week', 'name': 'Без цін'})
        plan = MealPlan.objects.get(name='Без цін')
        self.assertIsNone(plan.total_cost())
        self.assertRedirects(response, reverse('plan_detail', args=[plan.pk]))
        for url in [reverse('plan_detail', args=[plan.pk]), reverse('plan_list')]:
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, 'грн')

    def test_site_credits_the_data_source(self):
        self.assertContains(self.client.get('/'), 'USDA FoodData Central')

    def test_admin_list_works_without_prices(self):
        user = get_user_model().objects.create_superuser('admin-test', password=None)
        self.client.force_login(user)
        self.assertEqual(self.client.get('/admin/nutrition/recipe/').status_code, 200)
        self.assertEqual(self.client.get('/admin/nutrition/product/').status_code, 200)


def silpo_item(name, price, ratio=None, weighted=False, step=1, stock=10, available=True, slug='slug'):
    """Товар у форматі, який повертає пошук «Сільпо»."""
    return {
        'id': f'id-{slug}', 'companyId': 'company-1', 'branchId': 'branch-1',
        'name': name, 'slug': slug, 'price': price, 'displayRatio': ratio,
        'weighted': weighted, 'step': step, 'stock': stock, 'available': available,
    }


class SilpoOfferTests(SimpleTestCase):
    """Вибір товару й рахунок упаковок."""

    def setUp(self):
        """Два продукти: ваговий і штучний."""
        self.grechka = Product(name='гречка', unit='g')
        self.egg = Product(name='яйце', unit='pc', grams_per_piece=60)

    def test_parse_pack(self):
        cases = {
            '800г': (800, 'g'), '1кг': (1000, 'g'), '0,5л': (500, 'g'), '0.85л': (850, 'g'), '850мл': (850, 'g'),
            '10шт': (10, 'pc'), '5*80г': (400, 'g'), '500 г': (500, 'g'), '100Г': (100, 'g'),
            None: None, '': None, 'уп.': None, '2 уп 500г': None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(silpo.parse_pack(text), expected)

    def test_name_must_start_with_first_word_and_contain_the_rest(self):
        self.assertTrue(silpo.name_matches('Рис Trapeza довгозернистий', 'рис'))
        self.assertTrue(silpo.name_matches('Крупа Хатинка гречана ядриця', 'крупа гречана'))
        self.assertFalse(silpo.name_matches('Рисове борошно', 'рис'))
        self.assertFalse(silpo.name_matches('Салат з курячим філе', 'куряче філе'))
        self.assertFalse(silpo.name_matches('Корм для собак яловичина', 'яловичина'))
        self.assertFalse(silpo.name_matches('Нектар Вогняний томат', 'томат'))
        self.assertFalse(silpo.name_matches('', 'рис'))
        self.assertFalse(silpo.name_matches('Рис', ''))

    def test_pack_is_rounded_up_to_whole_packs(self):
        offer = silpo.make_offer(silpo_item('Крупа', 99, '800г'), self.grechka, 900)
        self.assertEqual(offer['quantity'], '2 шт')
        self.assertEqual(offer['cost'], 198)
        self.assertAlmostEqual(offer['used_cost'], 111.375)

    def test_weighted_item_uses_step_and_price_per_kilogram(self):
        offer = silpo.make_offer(silpo_item('Філе', 189, '100г', weighted=True, step=0.5), self.grechka, 212)
        self.assertEqual(offer['quantity'], '0.5 кг')
        self.assertAlmostEqual(offer['cost'], 94.5)
        self.assertAlmostEqual(offer['used_cost'], 40.068)

    def test_eggs_are_counted_in_pieces(self):
        offer = silpo.make_offer(silpo_item('Яйця', 100, '10шт'), self.egg, 660)
        self.assertEqual(offer['quantity'], '2 шт')
        self.assertEqual(offer['cost'], 200)
        self.assertAlmostEqual(offer['used_cost'], 110)

    def test_exact_amount_does_not_buy_extra_pack(self):
        self.assertEqual(silpo.make_offer(silpo_item('Крупа', 99, '800г'), self.grechka, 800)['quantity'], '1 шт')

    def test_unsuitable_items_are_skipped(self):
        cases = {
            'unavailable': silpo_item('Крупа', 99, '800г', available=False),
            'no stock for the amount': silpo_item('Крупа', 99, '800г', stock=1),
            'unknown pack': silpo_item('Крупа', 99, 'уп.'),
            'pieces for a weighed product': silpo_item('Крупа', 99, '10шт'),
        }
        for label, item in cases.items():
            with self.subTest(label):
                self.assertIsNone(silpo.make_offer(item, self.grechka, 900))
        self.assertIsNone(silpo.make_offer(silpo_item('Яйця', 99, '800г'), self.egg, 60))
        self.assertIsNone(silpo.make_offer(silpo_item('Яйця', 99, '100г', weighted=True, step=0.5), self.egg, 60))

    def test_offers_go_from_cheapest_per_kilogram_not_per_pack(self):
        items = [
            silpo_item('Крупа гречана дрібна', 90, '400г', slug='small'),
            silpo_item('Крупа гречана велика', 144, '1000г', slug='big'),
            silpo_item('Печиво гречане', 10, '500г', slug='other'),
        ]
        offers = silpo.offers_for(items, self.grechka, 'крупа гречана', 100)
        self.assertEqual([offer['id'] for offer in offers], ['id-big', 'id-small'])

    def test_no_match_gives_no_offers(self):
        self.assertEqual(silpo.offers_for([silpo_item('Печиво', 10, '500г')], self.grechka, 'крупа гречана', 100), [])

    def test_choose_offer(self):
        offers = [{'id': 'cheap'}, {'id': 'dear'}]
        self.assertEqual(silpo.choose_offer(offers, None)['id'], 'cheap')
        self.assertEqual(silpo.choose_offer(offers, 'dear')['id'], 'dear')
        self.assertEqual(silpo.choose_offer(offers, 'gone')['id'], 'cheap')
        self.assertIsNone(silpo.choose_offer(offers, silpo.SKIP))
        self.assertIsNone(silpo.choose_offer([], 'dear'))

    def test_same_moment_understands_both_time_formats(self):
        self.assertTrue(silpo.same_moment('2026-11-04T18:30:00Z', '2026-11-04T18:30:00+00:00'))
        self.assertTrue(silpo.same_moment('2026-11-04T20:30:00+02:00', '2026-11-04T18:30:00+00:00'))
        self.assertFalse(silpo.same_moment('2026-11-04T18:30:00Z', '2026-11-04T19:00:00Z'))
        self.assertFalse(silpo.same_moment(None, '2026-11-04T19:00:00Z'))
        self.assertFalse(silpo.same_moment('щось', 'щось'))

    def test_slot_label_shows_kyiv_time(self):
        label = silpo.slot_label({'start': '2026-11-04T18:30:00+00:00', 'end': '2026-11-04T20:00:00+00:00'})
        self.assertEqual(label, '04.11, 20:30–22:00')


class FakeConnection:
    """Підміна розмови із «Сільпо»: записує виклики й дає заготовлені відповіді."""

    def __init__(self, exists=True, delivery='DeliveryHome', slots=None, products=None, lines=None, timeslot=None,
                 drop_added=False, extra=None, calculation=None, ignore_remove=False):
        """Заготовлені дані: кошик і його рядки, спосіб доставки, слоти й товари за пошуками."""
        self.calls = []
        self.exists = exists
        self.delivery = delivery
        self.slots = [{'start': 'start-1', 'end': 'end-1', 'available': True, 'minOrderCost': 699}] if slots is None else slots
        self.products = products or {}
        self.lines = lines or []
        self.timeslot = timeslot
        self.drop_added = drop_added   # «Сільпо» може мовчки не додати товар
        self.ignore_remove = ignore_remove   # …або не прибрати
        self.extra = extra or {}
        self.calculation = calculation or {}

    def tool_names(self):
        """Назви інструментів у порядку викликів."""
        return [call[0] for call in self.calls]

    def call_tool(self, name, **arguments):
        """Відповідає як сервер і запам'ятовує назву інструмента. Незнайомий інструмент — помилка тесту."""
        self.calls.append((name, arguments))
        if name == 'silpo_get_my_shopping_cart':
            return {'success': True, 'exists': self.exists, 'shoppingCartId': 'cart-1' if self.exists else None}
        if name == 'silpo_get_shopping_cart_by_id':
            return {
                'success': True,
                **self.extra,
                'cart': {
                    'deliveryType': self.delivery,
                    'timeslot': self.timeslot,
                    'address': {'addressType': 'flat', 'phone': 'secret-phone', 'latitude': '50.4'},
                    'calculation': self.calculation,
                    'shipments': [{'id': 's1', 'branchId': 'branch-1', 'companyId': 'company-1', 'products': self.lines}],
                },
            }
        if name == 'silpo_add_cart_products':
            if not self.drop_added:
                for product in arguments['products']:
                    self.lines.append({'id': f"line-{product['productId']}", 'productId': product['productId'], 'quantity': product['quantity']})
            return {'success': True}
        if name == 'silpo_update_cart_products':
            for change in arguments['products']:
                for line in self.lines:
                    if line['id'] == change['id']:
                        line['quantity'] = change['quantity']
            return {'success': True}
        if name == 'silpo_remove_cart_products':
            if not self.ignore_remove:
                removed = {product['id'] for product in arguments['products']}
                self.lines[:] = [line for line in self.lines if line['id'] not in removed]
            return {'success': True}
        if name == 'silpo_update_shopping_cart':
            self.timeslot = arguments['timeslot']
            return {'success': True}
        if name == 'silpo_get_time_slots':
            return {'success': True, 'slots': self.slots}
        if name == 'silpo_find_products_batch':
            return {'success': True, 'queries': [
                {'query': query, 'products': self.products.get(query, [])} for query in arguments['products']
            ]}
        raise AssertionError(f'Несподіваний інструмент: {name}')


class SilpoPricesTests(TestCase):
    """Ціни для списку покупок."""

    def setUp(self):
        """Два продукти з пошуковими запитами й одна страва."""
        self.grechka = Product.objects.create(
            name='гречка', price=7, calories=343, proteins=13, fats=3.4, carbs=72, silpo_search='крупа гречана',
        )
        self.egg = Product.objects.create(
            name='яйце', unit='pc', grams_per_piece=60, price=3, calories=155, proteins=13, fats=11, carbs=1.1,
            silpo_search='яйця курячі',
        )
        recipe = Recipe.objects.create(name='Гречка з яйцем')
        RecipeIngredient.objects.create(recipe=recipe, product=self.grechka, grams=80)
        RecipeIngredient.objects.create(recipe=recipe, product=self.egg, grams=120)

    def connection(self):
        """Розмова, де знайдеться лише гречка."""
        return FakeConnection(products={'крупа гречана': [silpo_item('Крупа гречана', 99, '800г')]})

    def test_totals_and_missing_products(self):
        prices = silpo.find_prices(self.connection(), {self.grechka: 900, self.egg: 120})
        self.assertEqual(prices['basket_total'], 198)
        self.assertAlmostEqual(prices['used_total'], 111.375)
        self.assertEqual(prices['missing'], 1)
        self.assertEqual(prices['min_order'], 699)
        self.assertIsNone(prices['rows'][1]['offer'])

    def test_prices_only_use_read_tools(self):
        connection = self.connection()
        silpo.find_prices(connection, {self.grechka: 900})
        self.assertEqual([call[0] for call in connection.calls], [
            'silpo_get_my_shopping_cart', 'silpo_get_shopping_cart_by_id',
            'silpo_get_time_slots', 'silpo_find_products_batch',
        ])

    def test_search_uses_store_and_first_free_slot(self):
        slots = [{'start': 'busy', 'end': 'busy', 'available': False}, {'start': 'free', 'end': 'free-end', 'available': True}]
        connection = FakeConnection(slots=slots)
        silpo.find_prices(connection, {self.grechka: 100})
        search = connection.calls[-1][1]
        self.assertEqual(search['branchId'], 'branch-1')
        self.assertEqual(search['deliveryType'], 'DeliveryHome')
        self.assertEqual((search['timeslotStart'], search['timeslotEnd']), ('free', 'free-end'))
        self.assertEqual(search['products'], ['крупа гречана'])

    def test_empty_grams_are_not_searched(self):
        connection = self.connection()
        prices = silpo.find_prices(connection, {self.grechka: 0})
        self.assertEqual(prices['rows'], [])
        self.assertNotIn('silpo_find_products_batch', [call[0] for call in connection.calls])

    def test_no_cart_does_not_create_one(self):
        connection = FakeConnection(exists=False)
        with self.assertRaisesMessage(silpo.SilpoError, silpo.NO_STORE_MESSAGE):
            silpo.find_prices(connection, {self.grechka: 100})
        self.assertEqual([call[0] for call in connection.calls], ['silpo_get_my_shopping_cart'])

    def test_no_free_slots_shows_message(self):
        with self.assertRaisesMessage(silpo.SilpoError, silpo.NO_SLOTS_MESSAGE):
            silpo.find_prices(FakeConnection(slots=[{'start': 'a', 'end': 'b', 'available': False}]), {self.grechka: 100})

    def connect_browser(self):
        """Позначає цей браузер як підключений до «Сільпо»."""
        session = self.client.session
        silpo.save_tokens(session, TOKENS, 'client-1')
        session.save()

    def test_page_needs_login(self):
        response = self.client.get(reverse('silpo_prices'), {'period': 'week'})
        self.assertRedirects(response, '/?period=week', fetch_redirect_response=False)

    def test_page_shows_prices_and_never_the_token(self):
        self.connect_browser()
        with patch('nutrition.views.silpo.McpConnection', return_value=self.connection()):
            response = self.client.get(reverse('silpo_prices'), {'calories': '1500'})
        self.assertContains(response, 'Крупа гречана')
        self.assertContains(response, 'Не знайдено в цьому магазині')
        self.assertContains(response, 'href="/?calories=1500"')
        self.assertNotContains(response, 'access-secret')

    def test_page_handles_bad_targets_and_silpo_errors(self):
        self.connect_browser()
        response = self.client.get(reverse('silpo_prices'), {'calories': '-5'}, follow=True)
        self.assertContains(response, 'Калорії на день')
        with patch('nutrition.views.silpo.McpConnection', side_effect=silpo.SilpoError(silpo.UNAVAILABLE_MESSAGE)):
            response = self.client.get(reverse('silpo_prices'), follow=True)
        self.assertContains(response, silpo.UNAVAILABLE_MESSAGE)

    def test_planner_shows_price_button_only_when_connected(self):
        self.assertNotContains(self.client.get('/'), 'Показати ціни')
        self.connect_browser()
        self.assertContains(self.client.get('/?period=week'), f"{reverse('silpo_prices')}?period=week")

    def test_planner_page_never_calls_silpo(self):
        self.connect_browser()
        with patch('nutrition.silpo.requests.post') as post:
            self.client.get('/')
        post.assert_not_called()


SLOT_ONE = {'start': '2026-11-05T08:00:00+00:00', 'end': '2026-11-05T10:00:00+00:00', 'available': True, 'minOrderCost': 699}
SLOT_TWO = {'start': '2026-11-05T12:00:00+00:00', 'end': '2026-11-05T14:00:00+00:00', 'available': True, 'minOrderCost': 699}
SLOT_BUSY = {'start': '2026-11-05T06:00:00+00:00', 'end': '2026-11-05T08:00:00+00:00', 'available': False}


class SilpoCartTests(TestCase):
    """Вибір товарів, час доставки й додавання в кошик."""

    def setUp(self):
        """Гречка й куряче філе та страва, яка їх використовує."""
        self.grechka = Product.objects.create(
            name='гречка', calories=343, proteins=13, fats=3.4, carbs=71.5, silpo_search='крупа гречана',
        )
        self.chicken = Product.objects.create(
            name='філе', calories=120, proteins=22.5, fats=2.6, carbs=0, silpo_search='куряче філе',
        )
        recipe = Recipe.objects.create(name='Гречка з куркою')
        RecipeIngredient.objects.create(recipe=recipe, product=self.grechka, grams=80)
        RecipeIngredient.objects.create(recipe=recipe, product=self.chicken, grams=150)
        self.search = {
            'крупа гречана': [
                silpo_item('Крупа гречана дорога', 200, '1кг', slug='dear'),
                silpo_item('Крупа гречана дешева', 100, '1кг', slug='cheap'),
            ],
            'куряче філе': [silpo_item('Куряче філе', 189, '100г', weighted=True, step=0.5, slug='chicken')],
        }

    def connection(self, **kwargs):
        """Розмова із заготовленими товарами й двома вільними слотами."""
        kwargs.setdefault('slots', [SLOT_BUSY, SLOT_ONE, SLOT_TWO])
        kwargs.setdefault('timeslot', {'start': SLOT_ONE['start'], 'end': SLOT_ONE['end']})
        return FakeConnection(products=self.search, **kwargs)

    def shopping(self):
        """Список покупок: 500 г гречки й 300 г філе."""
        return {self.grechka: 500, self.chicken: 300}

    def test_cheapest_item_is_chosen_by_default(self):
        prices = silpo.find_prices(self.connection(), self.shopping())
        self.assertEqual(prices['rows'][0]['offer']['id'], 'id-cheap')
        self.assertEqual([offer['id'] for offer in prices['rows'][0]['offers']], ['id-cheap', 'id-dear'])
        self.assertEqual(prices['basket_total'], 100 + 189 * 0.5)

    def test_person_can_replace_an_item(self):
        prices = silpo.find_prices(self.connection(), self.shopping(), {self.grechka.pk: 'id-dear'})
        self.assertEqual(prices['rows'][0]['offer']['id'], 'id-dear')
        self.assertEqual(prices['basket_total'], 200 + 189 * 0.5)

    def test_skipped_product_is_left_out_of_totals(self):
        prices = silpo.find_prices(self.connection(), self.shopping(), {self.grechka.pk: silpo.SKIP})
        self.assertTrue(prices['rows'][0]['skipped'])
        self.assertIsNone(prices['rows'][0]['offer'])
        self.assertEqual(prices['basket_total'], 189 * 0.5)
        self.assertEqual(prices['missing'], 0)

    def test_chosen_item_stays_in_the_list_even_when_it_is_not_among_the_cheapest(self):
        self.search['крупа гречана'] = [
            silpo_item(f'Крупа гречана {index}', 100 + index, '1кг', slug=f's{index}') for index in range(silpo.MAX_OFFERS + 3)
        ]
        expensive = f's{silpo.MAX_OFFERS + 2}'
        prices = silpo.find_prices(self.connection(), self.shopping(), {self.grechka.pk: f'id-{expensive}'})
        self.assertEqual(len(prices['rows'][0]['offers']), silpo.MAX_OFFERS + 1)
        self.assertEqual(prices['rows'][0]['offer']['id'], f'id-{expensive}')

    def test_slot_comes_from_cart_when_it_is_still_free(self):
        prices = silpo.find_prices(self.connection(timeslot={'start': SLOT_TWO['start'], 'end': SLOT_TWO['end']}), self.shopping())
        self.assertEqual(prices['slot_start'], SLOT_TWO['start'])

    def test_stale_cart_slot_falls_back_to_first_free(self):
        prices = silpo.find_prices(self.connection(timeslot={'start': '2020-01-01T00:00:00Z', 'end': '2020-01-01T02:00:00Z'}), self.shopping())
        self.assertEqual(prices['slot_start'], SLOT_ONE['start'])
        self.assertEqual([slot['start'] for slot in prices['slots']], [SLOT_ONE['start'], SLOT_TWO['start']])

    def test_default_slot_avoids_limited_hours_but_person_can_still_choose_them(self):
        limited = {**SLOT_ONE, 'constraints': {'isLimitedCookedFood': True, 'isLimitedOwnCooking': True}}
        free = {**SLOT_TWO, 'constraints': {'isLimitedCookedFood': False, 'isLimitedOwnCooking': False}}
        stale = {'start': '2020-01-01T00:00:00Z', 'end': '2020-01-01T02:00:00Z'}
        connection = self.connection(slots=[limited, free], timeslot=stale)
        self.assertEqual(silpo.find_prices(connection, self.shopping())['slot_start'], free['start'])
        self.assertEqual(silpo.find_prices(connection, self.shopping(), requested_slot=limited['start'])['slot_start'], limited['start'])
        only_limited = self.connection(slots=[limited], timeslot=stale)
        self.assertEqual(silpo.find_prices(only_limited, self.shopping())['slot_start'], limited['start'])

    def test_person_can_choose_a_slot_and_a_busy_one_is_ignored(self):
        self.assertEqual(silpo.find_prices(self.connection(), self.shopping(), requested_slot=SLOT_TWO['start'])['slot_start'], SLOT_TWO['start'])
        self.assertEqual(silpo.find_prices(self.connection(), self.shopping(), requested_slot=SLOT_BUSY['start'])['slot_start'], SLOT_ONE['start'])

    def calls_of(self, connection, name):
        """Аргументи всіх викликів інструмента з цією назвою."""
        return [arguments for tool, arguments in connection.calls if tool == name]

    def test_cart_gets_new_products_and_result_is_checked(self):
        connection = self.connection()
        result = silpo.build_cart(connection, self.shopping())
        self.assertEqual(result['problems'], [])
        self.assertEqual(result['added'], {'cart_id': 'cart-1', 'products': {'id-cheap': 1, 'id-chicken': 0.5}})
        add = self.calls_of(connection, 'silpo_add_cart_products')[0]
        self.assertEqual(add['shoppingCartId'], 'cart-1')
        self.assertEqual(add['products'], [
            {'productId': 'id-cheap', 'companyId': 'company-1', 'branchId': 'branch-1', 'quantity': 1},
            {'productId': 'id-chicken', 'companyId': 'company-1', 'branchId': 'branch-1', 'quantity': 0.5},
        ])
        self.assertEqual(connection.tool_names()[-1], 'silpo_get_shopping_cart_by_id')

    def test_cart_uses_person_choices(self):
        connection = self.connection()
        silpo.build_cart(connection, self.shopping(), {self.grechka.pk: 'id-dear', self.chicken.pk: silpo.SKIP})
        add = self.calls_of(connection, 'silpo_add_cart_products')[0]
        self.assertEqual([product['productId'] for product in add['products']], ['id-dear'])

    def test_silently_dropped_product_is_reported_and_not_remembered(self):
        result = silpo.build_cart(self.connection(drop_added=True), self.shopping())
        self.assertEqual(result['problems'], ['Не вдалося додати: Крупа гречана дешева, Куряче філе.'])
        self.assertEqual(result['added']['products'], {})

    def test_person_item_is_raised_to_needed_amount_but_stays_theirs(self):
        connection = self.connection(lines=[{'id': 'line-1', 'productId': 'id-chicken', 'quantity': 0.25}])
        result = silpo.build_cart(connection, self.shopping())
        self.assertEqual(self.calls_of(connection, 'silpo_update_cart_products')[0]['products'], [{'id': 'line-1', 'quantity': 0.5}])
        self.assertEqual([product['productId'] for product in self.calls_of(connection, 'silpo_add_cart_products')[0]['products']], ['id-cheap'])
        self.assertEqual(result['added']['products'], {'id-cheap': 1})

    def test_larger_amount_of_person_item_is_not_reduced(self):
        connection = self.connection(lines=[
            {'id': 'line-1', 'productId': 'id-chicken', 'quantity': 3},
            {'id': 'line-2', 'productId': 'id-cheap', 'quantity': 2},
        ])
        silpo.build_cart(connection, self.shopping())
        self.assertNotIn('silpo_update_cart_products', connection.tool_names())
        self.assertNotIn('silpo_add_cart_products', connection.tool_names())

    def test_second_click_with_same_choice_changes_nothing(self):
        connection = self.connection()
        first = silpo.build_cart(connection, self.shopping())
        lines_after_first = [dict(line) for line in connection.lines]
        second = silpo.build_cart(connection, self.shopping(), added=first['added'])
        self.assertEqual(connection.lines, lines_after_first)
        self.assertEqual(second['added'], first['added'])
        self.assertNotIn('silpo_remove_cart_products', connection.tool_names())

    def test_new_choice_replaces_items_the_app_added_before(self):
        connection = self.connection()
        first = silpo.build_cart(connection, self.shopping())
        result = silpo.build_cart(connection, self.shopping(), {self.grechka.pk: 'id-dear'}, added=first['added'])
        self.assertEqual(self.calls_of(connection, 'silpo_remove_cart_products'), [{'shoppingCartId': 'cart-1', 'products': [{'id': 'line-id-cheap'}]}])
        self.assertEqual(sorted(line['productId'] for line in connection.lines), ['id-chicken', 'id-dear'])
        self.assertEqual(result['added']['products'], {'id-dear': 1, 'id-chicken': 0.5})

    def test_app_items_get_exact_amount_even_when_smaller(self):
        connection = self.connection()
        first = silpo.build_cart(connection, {self.chicken: 1200})
        self.assertEqual(connection.lines[0]['quantity'], 1.5)
        silpo.build_cart(connection, {self.chicken: 300}, added=first['added'])
        self.assertEqual(connection.lines[0]['quantity'], 0.5)

    def test_skipping_a_product_removes_what_the_app_added_for_it(self):
        connection = self.connection()
        first = silpo.build_cart(connection, self.shopping())
        silpo.build_cart(connection, self.shopping(), {self.grechka.pk: silpo.SKIP}, added=first['added'])
        self.assertEqual([line['productId'] for line in connection.lines], ['id-chicken'])

    def test_person_items_are_never_removed(self):
        connection = self.connection(lines=[{'id': 'own', 'productId': 'id-milk', 'name': 'Молоко', 'quantity': 1}])
        first = silpo.build_cart(connection, self.shopping())
        silpo.build_cart(connection, self.shopping(), {self.grechka.pk: 'id-dear'}, added=first['added'])
        self.assertIn('id-milk', [line['productId'] for line in connection.lines])
        removed = [product['id'] for call in self.calls_of(connection, 'silpo_remove_cart_products') for product in call['products']]
        self.assertNotIn('own', removed)

    def test_record_about_another_cart_is_ignored(self):
        connection = self.connection(lines=[{'id': 'line-1', 'productId': 'id-cheap', 'name': 'Крупа', 'quantity': 3}])
        silpo.build_cart(connection, {self.chicken: 300}, added={'cart_id': 'old-cart', 'products': {'id-cheap': 3}})
        self.assertNotIn('silpo_remove_cart_products', connection.tool_names())

    def test_failed_removal_is_reported(self):
        connection = self.connection(ignore_remove=True)
        first = silpo.build_cart(connection, self.shopping())
        connection.lines[0]['name'] = 'Крупа гречана дешева'
        result = silpo.build_cart(connection, self.shopping(), {self.grechka.pk: 'id-dear'}, added=first['added'])
        self.assertEqual(result['problems'], ['Не вдалося прибрати старі товари: Крупа гречана дешева.'])

    def test_stock_problem_names_the_item(self):
        connection = self.connection(
            lines=[
                {'id': 'a', 'productId': 'gone', 'name': 'Рис Trapeza', 'quantity': 1, 'weighted': False},
                {'id': 'b', 'productId': 'few', 'name': 'Куряче філе', 'quantity': 2, 'weighted': True},
            ],
            calculation={'validations': [
                {'level': 'error', 'type': 'product', 'message': 'product.offer.stock.max', 'context': {'productId': 'gone', 'stock': 0}},
                {'level': 'error', 'type': 'product', 'message': 'product.offer.stock.max', 'context': {'productId': 'few', 'stock': 1.5}},
            ]},
        )
        problems = silpo.read_cart(connection)['problems']
        self.assertIn('«Рис Trapeza» закінчився на вибраний час', problems[0])
        self.assertIn('«Куряче філе» є лише 1.5 кг', problems[1])

    def test_same_item_for_two_products_is_summed(self):
        self.search['куряче філе'] = [silpo_item('Куряче філе', 189, '1кг', slug='same')]
        self.search['крупа гречана'] = [silpo_item('Крупа гречана', 100, '1кг', slug='same')]
        connection = self.connection()
        silpo.build_cart(connection, self.shopping())
        add = [call for call in connection.calls if call[0] == 'silpo_add_cart_products'][0][1]
        self.assertEqual(add['products'], [{'productId': 'id-same', 'companyId': 'company-1', 'branchId': 'branch-1', 'quantity': 2}])

    def test_stale_slot_is_updated_first_with_address_from_cart(self):
        connection = self.connection(timeslot={'start': '2020-01-01T00:00:00Z', 'end': '2020-01-01T02:00:00Z'})
        silpo.build_cart(connection, self.shopping(), requested_slot=SLOT_TWO['start'])
        names = connection.tool_names()
        self.assertLess(names.index('silpo_update_shopping_cart'), names.index('silpo_add_cart_products'))
        update = connection.calls[names.index('silpo_update_shopping_cart')][1]
        self.assertEqual(update['timeslot'], {'start': SLOT_TWO['start'], 'end': SLOT_TWO['end']})
        self.assertEqual(update['deliveryType'], 'DeliveryHome')
        self.assertEqual(update['address']['phone'], 'secret-phone')
        self.assertEqual(update['shipments'], [{'companyId': 'company-1', 'branchId': 'branch-1'}])

    def test_valid_slot_is_not_touched(self):
        connection = self.connection()
        silpo.build_cart(connection, self.shopping())
        self.assertNotIn('silpo_update_shopping_cart', connection.tool_names())

    def test_nothing_to_add_changes_nothing(self):
        connection = self.connection(timeslot={'start': '2020-01-01T00:00:00Z', 'end': '2020-01-01T02:00:00Z'})
        with self.assertRaisesMessage(silpo.SilpoError, silpo.NOTHING_TO_ADD_MESSAGE):
            silpo.build_cart(connection, self.shopping(), {self.grechka.pk: silpo.SKIP, self.chicken.pk: silpo.SKIP})
        self.assertFalse(set(connection.tool_names()) & {
            'silpo_add_cart_products', 'silpo_update_cart_products', 'silpo_update_shopping_cart',
        })

    def test_read_cart_shows_only_what_page_needs(self):
        connection = self.connection(
            lines=[
                {'id': 'l', 'productId': 'p', 'name': 'Крупа', 'quantity': 2, 'weighted': False, 'total': 198, 'slug': 'krupa'},
                {'id': 'm', 'productId': 'q', 'name': 'Томат', 'quantity': 0.75, 'weighted': True, 'total': 72.74},
            ],
            calculation={'total': 500, 'totalAfterDiscounts': 450, 'productsTotal': 449, 'delivery': {'total': 1}, 'validations': [
                {'level': 'error', 'type': 'timeslot', 'message': 'timeslot.not_found', 'context': []},
                {'level': 'warning', 'type': 'x', 'message': 'new.code', 'context': []},
                {'level': 'info', 'type': 'order', 'message': 'order.payment_types.disabled', 'context': {}},
            ]},
            extra={'checkoutWebLink': 'https://silpo.ua/checkout/1', 'checkoutMobileLink': 'javascript:alert(1)'},
        )
        cart = silpo.read_cart(connection)
        self.assertEqual(cart['total'], 450)
        self.assertEqual(cart['products_total'], 449)
        self.assertEqual(cart['delivery_total'], 1)
        self.assertEqual(cart['slot'], silpo.slot_label(SLOT_ONE))
        self.assertEqual(cart['lines'], [
            {'name': 'Крупа', 'quantity': '2 шт', 'total': 198, 'url': silpo.PRODUCT_URL + 'krupa'},
            {'name': 'Томат', 'quantity': '0.75 кг', 'total': 72.74, 'url': None},
        ])
        self.assertEqual(cart['problems'], [
            silpo.VALIDATION_MESSAGES['timeslot.not_found'],
            f'{silpo.UNKNOWN_VALIDATION_MESSAGE} (new.code).',
        ])
        self.assertEqual(cart['web_link'], 'https://silpo.ua/checkout/1')
        self.assertIsNone(cart['mobile_link'])
        self.assertNotIn('secret-phone', str(cart))

    def test_time_limit_problem_names_the_item_and_hours_once(self):
        context = {'productIds': ['salted'], 'availablePeriod': {'start': '10:30', 'end': '22:01'}}
        connection = self.connection(
            lines=[
                {'id': 'a', 'productId': 'salted', 'name': 'Огірок солоний', 'quantity': 0.2, 'weighted': True},
                {'id': 'b', 'productId': 'other', 'name': 'Морква', 'quantity': 0.5, 'weighted': True},
            ],
            calculation={'validations': [
                {'level': 'error', 'type': 'timeslot', 'message': 'timeslot.cooked_food.limited', 'context': context},
                {'level': 'error', 'type': 'timeslot', 'message': 'timeslot.own_cooking.limited', 'context': context},
            ]},
        )
        problems = silpo.read_cart(connection)['problems']
        self.assertEqual(len(problems), 1)
        self.assertIn('Огірок солоний', problems[0])
        self.assertIn('з 10:30 до 22:01', problems[0])
        self.assertNotIn('Морква', problems[0])

    def test_time_limit_problem_with_empty_context_still_gives_message(self):
        connection = self.connection(calculation={'validations': [
            {'level': 'error', 'type': 'timeslot', 'message': 'timeslot.cooked_food.limited', 'context': []},
        ]})
        self.assertEqual(
            silpo.read_cart(connection)['problems'],
            [f'{silpo.UNKNOWN_VALIDATION_MESSAGE} (timeslot.cooked_food.limited).'],
        )

    def connect_browser(self):
        """Позначає цей браузер як підключений до «Сільпо»."""
        session = self.client.session
        silpo.save_tokens(session, TOKENS, 'client-1')
        session.save()

    def test_prices_page_offers_choices_and_only_reads(self):
        self.connect_browser()
        connection = self.connection()
        with patch('nutrition.views.silpo.McpConnection', return_value=connection):
            response = self.client.get(reverse('silpo_prices'), {
                'period': 'week', f'item_{self.grechka.pk}': 'id-dear', 'slot': SLOT_TWO['start'],
            })
        self.assertContains(response, f'name="item_{self.grechka.pk}"')
        self.assertContains(response, 'value="id-dear" selected')
        self.assertContains(response, 'Не купувати: вже є вдома')
        self.assertContains(response, 'name="period" value="week"')
        self.assertContains(response, 'Зібрати кошик у «Сільпо»')
        self.assertContains(response, 'href="/?period=week"')
        self.assertFalse(set(connection.tool_names()) & {
            'silpo_add_cart_products', 'silpo_update_cart_products', 'silpo_update_shopping_cart',
        })

    def tick(self, product):
        """Закреслює продукт у «Покупках» тижневого раціону."""
        self.client.post(reverse('shopping_check'), {'list_key': 'q:period=week', 'product': product.pk, 'bought': '1'})

    def test_prices_page_leaves_out_ticked_products(self):
        self.connect_browser()
        self.tick(self.grechka)
        connection = self.connection()
        with patch('nutrition.views.silpo.McpConnection', return_value=connection):
            response = self.client.get(reverse('silpo_prices'), {'period': 'week'})
        self.assertNotContains(response, f'name="item_{self.grechka.pk}"')
        self.assertContains(response, f'name="item_{self.chicken.pk}"')
        searched = [query for call in self.calls_of(connection, 'silpo_find_products_batch') for query in call['products']]
        self.assertEqual(searched, ['куряче філе'])

    def test_ticks_of_another_plan_do_not_hide_products(self):
        self.connect_browser()
        self.client.post(reverse('shopping_check'), {'list_key': 'q:period=day', 'product': self.grechka.pk, 'bought': '1'})
        with patch('nutrition.views.silpo.McpConnection', return_value=self.connection()):
            response = self.client.get(reverse('silpo_prices'), {'period': 'week'})
        self.assertContains(response, f'name="item_{self.grechka.pk}"')

    def test_cart_leaves_out_ticked_products_and_removes_ones_it_added(self):
        self.connect_browser()
        connection = self.connection()
        query = f'period=week&slot={SLOT_ONE["start"].replace("+", "%2B")}'
        with patch('nutrition.views.silpo.McpConnection', return_value=connection):
            self.client.post(reverse('silpo_cart'), {'query': query})
            self.assertEqual(sorted(line['productId'] for line in connection.lines), ['id-cheap', 'id-chicken'])
            self.tick(self.grechka)
            self.client.post(reverse('silpo_cart'), {'query': query})
        self.assertEqual([line['productId'] for line in connection.lines], ['id-chicken'])
        self.assertEqual(list(self.client.session[silpo.ADDED_KEY]['products']), ['id-chicken'])

    def test_cart_button_needs_login(self):
        with patch('nutrition.views.silpo.McpConnection') as connection:
            response = self.client.post(reverse('silpo_cart'), {'query': ''})
        self.assertRedirects(response, '/', fetch_redirect_response=False)
        connection.assert_not_called()

    def test_cart_button_needs_csrf_token(self):
        guarded = self.client_class(enforce_csrf_checks=True)
        self.assertEqual(guarded.post(reverse('silpo_cart'), {'query': ''}).status_code, 403)

    def test_cart_button_adds_chosen_items_and_shows_cart(self):
        self.connect_browser()
        connection = self.connection(
            extra={'checkoutWebLink': 'https://silpo.ua/checkout/1'},
            calculation={'totalAfterDiscounts': 321},
        )
        query = f'period=week&item_{self.grechka.pk}=id-dear&slot={SLOT_ONE["start"].replace("+", "%2B")}'
        with patch('nutrition.views.silpo.McpConnection', return_value=connection):
            response = self.client.post(reverse('silpo_cart'), {'query': query}, follow=True)
        add = [call for call in connection.calls if call[0] == 'silpo_add_cart_products'][0][1]
        self.assertIn('id-dear', [product['productId'] for product in add['products']])
        self.assertContains(response, 'Кошик «Сільпо» зібрано')
        self.assertContains(response, 'Оформити на сайті')
        self.assertContains(response, '321,00 грн')          # українською дробова частина — після коми
        self.assertContains(response, '<p class="silpo-text num">Час доставки: 05.11, 10:00–12:00.</p>')
        self.assertNotContains(response, 'secret-phone')
        self.assertNotContains(response, 'access-secret')
        self.assertEqual(sorted(self.client.session[silpo.ADDED_KEY]['products']), ['id-chicken', 'id-dear'])

        # другий раз з іншим вибором: старий товар застосунку прибирається, а не лишається поруч
        query = f'period=week&slot={SLOT_ONE["start"].replace("+", "%2B")}'
        with patch('nutrition.views.silpo.McpConnection', return_value=connection):
            self.client.post(reverse('silpo_cart'), {'query': query})
        self.assertEqual(sorted(line['productId'] for line in connection.lines), ['id-cheap', 'id-chicken'])

    def test_prices_page_says_how_many_items_are_already_in_cart(self):
        self.connect_browser()
        connection = self.connection(lines=[{'id': 'own', 'productId': 'id-milk', 'name': 'Молоко', 'quantity': 1}])
        with patch('nutrition.views.silpo.McpConnection', return_value=connection):
            response = self.client.get(reverse('silpo_prices'))
        self.assertContains(response, 'Зараз у кошику товарів: 1')

    def test_logout_forgets_what_the_app_added(self):
        self.connect_browser()
        session = self.client.session
        session[silpo.ADDED_KEY] = {'cart_id': 'cart-1', 'products': {'id-cheap': 1}}
        session.save()
        with patch('nutrition.silpo.requests.post'):
            self.client.post(reverse('silpo_logout'), {'next': '/'})
        self.assertNotIn(silpo.ADDED_KEY, self.client.session)

    def test_cart_button_reports_silpo_errors_on_prices_page(self):
        self.connect_browser()
        with patch('nutrition.views.silpo.McpConnection', side_effect=silpo.SilpoError(silpo.UNAVAILABLE_MESSAGE)):
            response = self.client.post(reverse('silpo_cart'), {'query': 'period=week'})
        self.assertRedirects(response, f"{reverse('silpo_prices')}?period=week", fetch_redirect_response=False)

    def test_cart_page_needs_login_and_handles_empty_cart(self):
        self.assertRedirects(self.client.get(reverse('silpo_cart')), '/', fetch_redirect_response=False)
        self.connect_browser()
        connection = self.connection(calculation={'totalAfterDiscounts': 99, 'validations': [
            {'level': 'error', 'type': 'order', 'message': 'order.cost.min', 'context': {}},
        ]})
        with patch('nutrition.views.silpo.McpConnection', return_value=connection):
            response = self.client.get(reverse('silpo_cart'))
        self.assertContains(response, 'Кошик порожній')
        self.assertContains(response, 'Відкрити сайт «Сільпо»')
        self.assertContains(response, 'менша за мінімальне замовлення')

    def test_strange_item_keys_are_ignored(self):
        from nutrition.views import silpo_item_choices
        self.assertEqual(silpo_item_choices({'item_5': 'a', 'item_abc': 'b', 'item_²': 'c', 'other': 'd'}), {5: 'a'})


class SilpoSubstitutionTests(TestCase):
    """Оброблені товари й попередження про заміну через нестачу."""

    def setUp(self):
        """Куряче філе, яке купують на вагу."""
        self.chicken = Product.objects.create(
            name='філе', calories=120, proteins=22.5, fats=2.6, carbs=0, silpo_search='куряче філе',
        )

    def prices(self, items, choices=None, grams=300):
        """Ціни для 300 г філе із заготовленими результатами пошуку."""
        connection = FakeConnection(slots=[SLOT_ONE], products={'куряче філе': items})
        return silpo.find_prices(connection, {self.chicken: grams}, choices)

    def test_processed_goods_need_the_word_in_the_search(self):
        self.assertFalse(silpo.name_matches('Огірок солоний', 'огірок'))
        self.assertFalse(silpo.name_matches('Огірок ПП Діана-М Бочкові соління', 'огірок'))
        self.assertFalse(silpo.name_matches('Банан «Премія» сушений', 'банан'))
        self.assertFalse(silpo.name_matches('Капуста квашена', 'капуста'))
        self.assertFalse(silpo.name_matches('Куряче філе копчене', 'куряче філе'))
        self.assertFalse(silpo.name_matches('Квасоля консервована', 'квасоля'))
        self.assertTrue(silpo.name_matches('Огірок солоний', 'огірок солоний'))
        self.assertTrue(silpo.name_matches('Картопля біла для смаження та запікання', 'картопля'))
        self.assertTrue(silpo.name_matches('Огірок', 'огірок'))

    def test_no_warning_when_cheapest_is_available(self):
        row = self.prices([silpo_item('Куряче філе', 189, '100г', weighted=True, step=0.5, slug='a')])['rows'][0]
        self.assertIsNone(row['warning'])

    def test_warning_when_cheapest_has_too_little(self):
        prices = self.prices([
            silpo_item('Куряче філе', 189, '100г', weighted=True, step=0.5, stock=0.3, slug='cheap'),
            silpo_item('Куряче філе зі стегна', 282, '100г', weighted=True, step=0.5, slug='thigh'),
        ])
        row = prices['rows'][0]
        self.assertEqual(row['offer']['id'], 'id-thigh')
        self.assertEqual(row['warning'], 'Найдешевшого товару «Куряче філе» є лише 0.3 кг, а потрібно більше, тому вибрано інший.')
        self.assertEqual(prices['warnings'], 1)

    def test_warning_when_cheapest_is_out_of_stock(self):
        row = self.prices([
            silpo_item('Куряче філе', 189, '100г', weighted=True, step=0.5, available=False, slug='cheap'),
            silpo_item('Куряче філе зі стегна', 282, '100г', weighted=True, step=0.5, slug='thigh'),
        ])['rows'][0]
        self.assertEqual(row['warning'], 'Найдешевшого товару «Куряче філе» зараз немає, тому вибрано інший.')

    def test_warning_when_nothing_is_enough(self):
        row = self.prices([silpo_item('Куряче філе', 189, '100г', weighted=True, step=0.5, stock=0.3, slug='cheap')])['rows'][0]
        self.assertIsNone(row['offer'])
        self.assertEqual(row['warning'], 'Найдешевшого товару «Куряче філе» є лише 0.3 кг, а потрібно більше.')

    def test_person_choice_of_a_dearer_item_gives_no_warning(self):
        items = [
            silpo_item('Куряче філе', 189, '100г', weighted=True, step=0.5, slug='cheap'),
            silpo_item('Куряче філе зі стегна', 282, '100г', weighted=True, step=0.5, slug='thigh'),
        ]
        self.assertIsNone(self.prices(items, {self.chicken.pk: 'id-thigh'})['rows'][0]['warning'])
        self.assertIsNone(self.prices(items, {self.chicken.pk: silpo.SKIP})['rows'][0]['warning'])

    def test_warning_when_chosen_item_ran_out(self):
        items = [
            silpo_item('Куряче філе', 189, '100г', weighted=True, step=0.5, slug='cheap'),
            silpo_item('Куряче філе зі стегна', 282, '100г', weighted=True, step=0.5, stock=0.2, slug='thigh'),
        ]
        row = self.prices(items, {self.chicken.pk: 'id-thigh'})['rows'][0]
        self.assertEqual(row['offer']['id'], 'id-cheap')
        self.assertEqual(row['warning'], 'Вибраного раніше товару вже не вистачає, тому вибрано інший.')

    def test_page_marks_rows_and_shows_summary(self):
        session = self.client.session
        silpo.save_tokens(session, TOKENS, 'client-1')
        session.save()
        recipe = Recipe.objects.create(name='Філе')
        RecipeIngredient.objects.create(recipe=recipe, product=self.chicken, grams=150)
        connection = FakeConnection(slots=[SLOT_ONE], products={'куряче філе': [
            silpo_item('Куряче філе', 189, '100г', weighted=True, step=0.5, stock=0.3, slug='cheap'),
            silpo_item('Куряче філе зі стегна', 282, '100г', weighted=True, step=0.5, slug='thigh'),
        ]})
        with patch('nutrition.views.silpo.McpConnection', return_value=connection):
            response = self.client.get(reverse('silpo_prices'))
        self.assertContains(response, 'class="silpo-warning"')
        self.assertContains(response, 'позначених рядків: 1')


class McpConnectionTests(SimpleTestCase):
    """Розмова з MCP-сервером."""

    def setUp(self):
        """Сесія людини, яка вже увійшла, і підмінена мережа."""
        self.session = {}
        silpo.save_tokens(self.session, TOKENS, 'client-1')
        patcher = patch('nutrition.silpo.requests.post')
        self.post = patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self, *answers):
        """Відкриває розмову: перші дві відповіді — на initialize і notifications/initialized."""
        opening = fake_response({'jsonrpc': '2.0', 'id': 1, 'result': {}})
        opening.headers['Mcp-Session-Id'] = 'session-1'
        self.post.side_effect = [opening, fake_response(b'', status=202), *answers]
        return silpo.McpConnection(self.session)

    def test_sends_token_and_session_id(self):
        answer = fake_response({'jsonrpc': '2.0', 'id': 2, 'result': {'tools': []}})
        connection = self.connect(answer)
        self.assertEqual(connection.request('tools/list'), {'tools': []})
        headers = self.post.call_args.kwargs['headers']
        self.assertEqual(headers['Authorization'], 'Bearer access-secret')
        self.assertEqual(headers['Mcp-Session-Id'], 'session-1')

    def test_reads_event_stream_with_cyrillic(self):
        body = 'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"name":"гречка"}}\n\n'.encode()
        connection = self.connect(fake_response(body, content_type='text/event-stream'))
        self.assertEqual(connection.request('tools/list'), {'name': 'гречка'})

    def test_expired_login_is_forgotten(self):
        connection = self.connect(fake_response({}, status=401))
        with self.assertRaises(silpo.SilpoLoginRequired):
            connection.request('tools/list')
        self.assertNotIn(silpo.TOKENS_KEY, self.session)

    def test_rate_limit_and_server_errors_have_clear_messages(self):
        connection = self.connect(fake_response({}, status=429))
        with self.assertRaisesMessage(silpo.SilpoError, silpo.TOO_MANY_REQUESTS_MESSAGE):
            connection.request('tools/list')

        connection = self.connect(fake_response({'jsonrpc': '2.0', 'id': 2, 'error': {'code': -32601}}))
        with self.assertRaisesMessage(silpo.SilpoError, silpo.UNAVAILABLE_MESSAGE):
            connection.request('nothing')

    def test_tool_returns_structured_data(self):
        answer = fake_response({'jsonrpc': '2.0', 'id': 2, 'result': {'structuredContent': {'success': True, 'exists': True}}})
        connection = self.connect(answer)
        self.assertEqual(connection.call_tool('silpo_get_my_shopping_cart'), {'success': True, 'exists': True})
        self.assertEqual(self.post.call_args.kwargs['json']['params']['name'], 'silpo_get_my_shopping_cart')

    def test_tool_errors_have_clear_message(self):
        for result in [{'isError': True, 'content': []}, {'structuredContent': {'success': False}}, {'content': []}]:
            with self.subTest(result=result):
                connection = self.connect(fake_response({'jsonrpc': '2.0', 'id': 2, 'result': result}))
                with self.assertRaisesMessage(silpo.SilpoError, silpo.UNAVAILABLE_MESSAGE):
                    connection.call_tool('silpo_get_my_shopping_cart')


class AccountTests(TestCase):
    """Етап 13.1: реєстрація, вхід, вихід, захист від підбору пароля."""
    PASSWORD = 'Smachnyi-borshch-42'

    def setUp(self):
        cache.clear()   # лічильники спроб живуть у кеші, а він спільний для всіх тестів

    def register(self, email='Olena@Example.com ', password=None, password2=None, **extra):
        password = password or self.PASSWORD
        data = {'email': email, 'password1': password, 'password2': password2 or password, **extra}
        return self.client.post(reverse('register'), data)

    def login(self, email='olena@example.com', password=None, **extra):
        return self.client.post(reverse('login'), {'email': email, 'password': password or self.PASSWORD, **extra})

    def make_user(self, email='olena@example.com'):
        return get_user_model().objects.create_user(username=email, email=email, password=self.PASSWORD)

    def test_register_creates_user_and_logs_in(self):
        response = self.register()
        self.assertRedirects(response, reverse('planner'), fetch_redirect_response=False)
        user = get_user_model().objects.get()
        self.assertEqual((user.username, user.email), ('olena@example.com', 'olena@example.com'))
        self.assertNotEqual(user.password, self.PASSWORD)            # пароль лежить лише як хеш
        self.assertTrue(user.check_password(self.PASSWORD))
        self.assertEqual(int(self.client.session['_auth_user_id']), user.pk)

    def test_register_rejects_bad_input(self):
        self.make_user()
        cases = [
            ({'email': 'OLENA@example.com'}, 'Акаунт із цією поштою вже є'),
            ({'email': 'not-an-email'}, 'Це не схоже на адресу пошти'),
            ({'email': ''}, 'Вкажи пошту'),
            ({'email': 'a' * 140 + '@example.com'}, 'Пошта задовга'),
            ({'email': 'new@example.com', 'password2': 'other-password-1'}, 'Паролі не збігаються'),
            ({'email': 'new@example.com', 'password': '12345678'}, 'Пароль'),     # надто простий і лише цифри
            ({'email': 'new@example.com', 'password': 'short'}, 'Пароль'),
        ]
        for data, message in cases:
            with self.subTest(data=data):
                response = self.register(**data)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, message)
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_weak_password_message_is_ukrainian(self):
        html = self.register(email='new@example.com', password='12345678').content.decode()
        self.assertNotIn('This password', html)

    def test_register_keeps_session_data(self):
        session = self.client.session
        session['bought'] = {'q:period=week': [1, 2]}
        session[silpo.TOKENS_KEY] = dict(TOKENS)
        session.save()
        self.register()
        self.assertEqual(self.client.session[silpo.TOKENS_KEY]['access_token'], 'access-secret')   # «Сільпо» лишилось
        self.assertNotIn('bought', self.client.session)                                           # галочки переїхали в акаунт
        self.assertEqual(BoughtList.objects.get(key='q:period=week').product_ids, [1, 2])

    def test_login_with_any_letter_case(self):
        user = self.make_user()
        response = self.login(email='  Olena@EXAMPLE.com')
        self.assertRedirects(response, reverse('planner'), fetch_redirect_response=False)
        self.assertEqual(int(self.client.session['_auth_user_id']), user.pk)

    def test_wrong_password_and_unknown_email_look_the_same(self):
        self.make_user()
        wrong = self.login(password='wrong-password-1').content.decode()
        unknown = self.login(email='nobody@example.com').content.decode()
        for html in (wrong, unknown):
            self.assertIn('Неправильна пошта або пароль', html)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_next_url_is_followed_only_inside_the_site(self):
        self.make_user()
        response = self.login(next='/shopping/?period=week')
        self.assertRedirects(response, '/shopping/?period=week', fetch_redirect_response=False)
        self.client.post(reverse('logout'))
        for bad in ['https://evil.example/', '//evil.example/', 'javascript:alert(1)']:
            with self.subTest(next=bad):
                response = self.login(next=bad)
                self.assertRedirects(response, reverse('planner'), fetch_redirect_response=False)
                self.client.post(reverse('logout'))

    def test_login_page_keeps_next_from_address(self):
        html = self.client.get(reverse('login'), {'next': '/plans/'}).content.decode()
        self.assertIn('name="next" value="/plans/"', html)
        self.assertIn(f'{reverse("register")}?next=/plans/', html)
        html = self.client.get(reverse('login'), {'next': 'https://evil.example/'}).content.decode()
        form = html[html.index('action="/accounts/login/"'):]
        self.assertNotIn('evil', form)          # ні в прихованому полі, ні в посиланні на реєстрацію

    def test_lockout_after_too_many_failures(self):
        self.make_user()
        for _ in range(login_limits.EMAIL_FAILURE_LIMIT):
            self.login(password='wrong-password-1')
        response = self.login()     # навіть правильний пароль зараз не пускає
        self.assertContains(response, 'Забагато невдалих спроб')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.make_user('other@example.com')
        self.assertEqual(self.login(email='other@example.com').status_code, 302)   # інша пошта не заблокована

    def test_successful_login_resets_failures(self):
        self.make_user()
        for _ in range(login_limits.EMAIL_FAILURE_LIMIT - 1):
            self.login(password='wrong-password-1')
        self.assertEqual(self.login().status_code, 302)
        self.client.post(reverse('logout'))
        for _ in range(login_limits.EMAIL_FAILURE_LIMIT - 1):
            self.login(password='wrong-password-1')
        self.assertEqual(self.login().status_code, 302)

    def test_lockout_by_address(self):
        self.make_user()
        for number in range(login_limits.IP_FAILURE_LIMIT):
            self.login(email=f'guess{number}@example.com')
        self.assertContains(self.login(), 'Забагато невдалих спроб')

    def test_empty_password_is_not_counted(self):
        self.make_user()
        for _ in range(login_limits.EMAIL_FAILURE_LIMIT + 2):
            self.client.post(reverse('login'), {'email': 'olena@example.com', 'password': ''})
        self.assertEqual(self.login().status_code, 302)

    def test_empty_forms_show_errors(self):
        for name, message in [('login', 'Вкажи пошту'), ('register', 'Вкажи пошту')]:
            with self.subTest(page=name):
                self.assertContains(self.client.post(reverse(name), {}), message)

    def test_registration_limit_by_address(self):
        for number in range(login_limits.REGISTER_LIMIT):
            self.register(email=f'user{number}@example.com')
            self.client.post(reverse('logout'))
        response = self.register(email='one-more@example.com')
        self.assertContains(response, 'Забагато нових акаунтів')
        self.assertEqual(get_user_model().objects.count(), login_limits.REGISTER_LIMIT)

    def test_logout_needs_post_and_clears_silpo(self):
        self.make_user()
        self.login()
        session = self.client.session
        session[silpo.TOKENS_KEY] = dict(TOKENS)
        session.save()
        self.assertEqual(self.client.get(reverse('logout')).status_code, 405)
        self.assertRedirects(self.client.post(reverse('logout')), reverse('planner'), fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertNotIn(silpo.TOKENS_KEY, self.client.session)

    def test_account_page_needs_login(self):
        response = self.client.get(reverse('account'))
        self.assertRedirects(response, f'{reverse("login")}?next={reverse("account")}', fetch_redirect_response=False)
        self.make_user()
        self.login()
        self.assertContains(self.client.get(reverse('account')), 'olena@example.com')

    def test_navigation_shows_login_or_profile(self):
        html = self.client.get('/', {'period': 'week'}).content.decode()
        self.assertIn(f'{reverse("login")}?next=/%3Fperiod%3Dweek', html)
        self.assertNotIn('Профіль', html)
        self.make_user()
        self.login()
        html = self.client.get('/').content.decode()
        self.assertIn('Профіль', html)
        self.assertNotIn('>Увійти<', html)

    def test_logged_in_user_skips_login_and_register(self):
        self.make_user()
        self.login()
        for name in ('login', 'register'):
            with self.subTest(page=name):
                self.assertRedirects(self.client.get(reverse(name)), reverse('planner'), fetch_redirect_response=False)


class OwnershipTests(RecipeDataMixin, TestCase):
    """Етап 13.2: раціони, галочки й ціль належать акаунту."""

    def setUp(self):
        self.make_recipes()
        self.owner = make_account('owner@example.com')
        self.other = make_account('other@example.com')

    def save(self, name='Мій', query='period=week'):
        self.client.post(reverse('plan_save'), {'query': query, 'name': name})
        return MealPlan.objects.get(name=name)

    def test_guest_is_asked_to_log_in_before_saving(self):
        response = self.client.post(reverse('plan_save'), {'query': 'period=week&variant=2', 'name': 'Гість'})
        self.assertRedirects(response, f'{reverse("login")}?next=%2F%3Fperiod%3Dweek%26variant%3D2', fetch_redirect_response=False)
        self.assertFalse(MealPlan.objects.exists())
        html = self.client.get('/', {'period': 'week'}).content.decode()
        self.assertIn('Увійти, щоб зберегти', html)
        self.assertNotIn('action="/plans/save/"', html)

    def test_saved_plan_belongs_to_its_author(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.save().owner, self.owner)

    def test_plans_are_private(self):
        self.client.force_login(self.owner)
        mine = self.save('Мій')
        ownerless = MealPlan.objects.create(name='Старий', period='day', days_count=1, calories=2000, protein_pct=30, fat_pct=30, carbs_pct=40)
        self.client.force_login(self.other)
        theirs = self.save('Чужий')
        html = self.client.get(reverse('plan_list')).content.decode()
        self.assertIn('Чужий', html)
        self.assertNotIn('Мій', html)
        self.assertNotIn('Старий', html)
        for plan in (mine, ownerless):
            with self.subTest(plan=plan.name):
                self.assertEqual(self.client.get(reverse('plan_detail', args=[plan.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('plan_detail', args=[theirs.pk])).status_code, 200)

    def test_guest_cannot_open_saved_plans(self):
        self.client.force_login(self.owner)
        plan = self.save()
        self.client.logout()
        for url in (reverse('plan_list'), reverse('plan_detail', args=[plan.pk])):
            with self.subTest(url=url):
                self.assertRedirects(self.client.get(url), f'{reverse("login")}?next={url}', fetch_redirect_response=False)

    def test_deleting_account_deletes_its_plans(self):
        self.client.force_login(self.owner)
        self.save()
        self.owner.delete()
        self.assertFalse(MealPlan.objects.exists())

    def test_claim_plans_command(self):
        MealPlan.objects.create(name='Старий', period='day', days_count=1, calories=2000, protein_pct=30, fat_pct=30, carbs_pct=40)
        out = io.StringIO()
        call_command('claim_plans', ' Owner@Example.com', stdout=out)
        self.assertIn('Раціонів передано: 1', out.getvalue())
        self.assertEqual(MealPlan.objects.get().owner, self.owner)
        with self.assertRaises(CommandError):
            call_command('claim_plans', 'nobody@example.com', stdout=io.StringIO())

    # --- галочки ---

    def check(self, client, product, bought=True, key='q:period=week'):
        return client.post(reverse('shopping_check'), {'list_key': key, 'product': product.pk, 'bought': '1' if bought else '0', 'next': '/'})

    def test_ticks_follow_the_account_to_another_device(self):
        self.client.force_login(self.owner)
        self.check(self.client, self.products['protein'])
        self.assertNotIn('bought', self.client.session)
        phone = Client()
        phone.force_login(self.owner)
        self.assertIn('data-bought-count>1<', phone.get('/shopping/', {'period': 'week'}).content.decode())
        stranger = Client()
        stranger.force_login(self.other)
        self.assertIn('data-bought-count>0<', stranger.get('/shopping/', {'period': 'week'}).content.decode())

    def test_uncheck_and_reset_in_account(self):
        self.client.force_login(self.owner)
        self.check(self.client, self.products['protein'])
        self.check(self.client, self.products['fat'])
        self.check(self.client, self.products['protein'], bought=False)
        self.assertEqual(BoughtList.objects.get().product_ids, [self.products['fat'].pk])
        self.client.post(reverse('shopping_check'), {'list_key': 'q:period=week', 'reset': '1', 'next': '/'})
        self.assertFalse(BoughtList.objects.exists())

    def test_guest_ticks_join_account_on_login(self):
        self.client.force_login(self.owner)
        self.check(self.client, self.products['protein'])
        self.client.logout()
        self.check(self.client, self.products['fat'])                    # гість у тому ж браузері
        self.client.post(reverse('login'), {'email': 'owner@example.com', 'password': 'Smachnyi-borshch-42'})
        ids = BoughtList.objects.get(user=self.owner).product_ids
        self.assertEqual(ids, sorted([self.products['protein'].pk, self.products['fat'].pk]))
        self.assertNotIn('bought', self.client.session)

    def test_broken_session_ticks_are_skipped_on_login(self):
        session = self.client.session
        session['bought'] = {'evil': [1], 'q:period=day': ['x', -5, 3], 'plan:1': 'not-a-list'}
        session.save()
        self.client.post(reverse('login'), {'email': 'owner@example.com', 'password': 'Smachnyi-borshch-42'})
        self.assertEqual(list(BoughtList.objects.values_list('key', 'product_ids')), [('q:period=day', [3])])

    def test_account_keeps_only_recent_lists(self):
        self.client.force_login(self.owner)
        for index in range(views.MAX_ACCOUNT_BOUGHT_LISTS + 5):
            self.check(self.client, self.products['protein'], key=f'q:calories={1000 + index}')
        keys = set(BoughtList.objects.values_list('key', flat=True))
        self.assertEqual(len(keys), views.MAX_ACCOUNT_BOUGHT_LISTS)
        self.assertIn(f'q:calories={1000 + views.MAX_ACCOUNT_BOUGHT_LISTS + 4}', keys)
        self.assertNotIn('q:calories=1000', keys)

    # --- ціль ---

    def goal(self, **changes):
        data = {'period': 'week', 'days': '3', 'calories': '1800', 'protein_pct': '35', 'fat_pct': '25', 'carbs_pct': '40', **changes}
        return self.client.post(reverse('goal_save'), data)

    def test_goal_form_saves_for_account_and_not_for_guest(self):
        self.assertIn('<form method="get" action="/" class="goal-form">', self.client.get('/').content.decode())
        self.client.force_login(self.owner)
        self.assertIn('<form method="post" action="/goal/save/" class="goal-form">', self.client.get('/').content.decode())
        response = self.goal()
        self.assertRedirects(response, '/?period=week&days=3&calories=1800&protein_pct=35&fat_pct=25&carbs_pct=40', fetch_redirect_response=False)
        profile = Profile.objects.get(user=self.owner)
        self.assertEqual((profile.calories, profile.protein_pct, profile.period), (1800, 35, 'week'))

    def test_saved_goal_opens_when_address_has_none(self):
        self.client.force_login(self.owner)
        self.goal()
        for path in ('/', '/shopping/'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertIn('calories=1800', response['Location'])
                self.assertTrue(response['Location'].startswith(path + '?'))
        response = self.client.get('/', {'day': '2'})                    # вибір дня лишається
        self.assertIn('day=2', response['Location'])
        self.assertEqual(self.client.get('/', {'calories': '2500'}).status_code, 200)   # свої параметри — без підміни
        stranger = Client()
        stranger.force_login(self.other)
        self.assertEqual(stranger.get('/').status_code, 200)              # без збереженої цілі — як раніше

    def test_impossible_goal_is_not_saved(self):
        self.client.force_login(self.owner)
        for bad in ({'protein_pct': '90'}, {'calories': '999999'}):
            with self.subTest(bad=bad):
                self.assertEqual(self.goal(**bad).status_code, 302)
        self.assertFalse(Profile.objects.exists())

    def test_goal_save_needs_login_and_post(self):
        response = self.goal()
        self.assertTrue(response['Location'].startswith(reverse('login')))
        self.assertFalse(Profile.objects.exists())
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse('goal_save')).status_code, 405)


class PlanDeleteTests(RecipeDataMixin, TestCase):
    """Кнопка «Видалити» у збережених раціонах."""

    def setUp(self):
        self.make_recipes()
        self.owner = make_account('owner@example.com')
        self.client.force_login(self.owner)
        self.client.post(reverse('plan_save'), {'query': 'period=week', 'name': 'Тиждень'})
        self.plan = MealPlan.objects.get()

    def test_owner_deletes_plan_with_items_and_ticks(self):
        key = f'plan:{self.plan.pk}'
        self.client.post(reverse('shopping_check'), {'list_key': key, 'product': self.products['fat'].pk, 'bought': '1', 'next': '/'})
        self.client.post(reverse('shopping_check'), {'list_key': 'q:period=week', 'product': self.products['fat'].pk, 'bought': '1', 'next': '/'})
        response = self.client.post(reverse('plan_delete', args=[self.plan.pk]))
        self.assertRedirects(response, reverse('plan_list'), fetch_redirect_response=False)
        self.assertFalse(MealPlan.objects.exists())
        self.assertFalse(PlanItem.objects.exists())
        self.assertEqual(list(BoughtList.objects.values_list('key', flat=True)), ['q:period=week'])   # інші списки лишились
        self.assertContains(self.client.get(reverse('plan_list')), 'Раціон «Тиждень» видалено')

    def test_buttons_are_on_list_and_plan_page(self):
        url = reverse('plan_delete', args=[self.plan.pk])
        for page in (reverse('plan_list'), reverse('plan_detail', args=[self.plan.pk])):
            with self.subTest(page=page):
                html = self.client.get(page).content.decode()
                self.assertIn(f'action="{url}" data-confirm="Видалити раціон «Тиждень»?', html)

    def test_cannot_delete_someone_elses_plan(self):
        stranger = Client()
        stranger.force_login(make_account('other@example.com'))
        self.assertEqual(stranger.post(reverse('plan_delete', args=[self.plan.pk])).status_code, 404)
        guest = Client()
        self.assertTrue(guest.post(reverse('plan_delete', args=[self.plan.pk]))['Location'].startswith(reverse('login')))
        self.assertTrue(MealPlan.objects.exists())

    def test_delete_needs_post(self):
        self.assertEqual(self.client.get(reverse('plan_delete', args=[self.plan.pk])).status_code, 405)
        self.assertEqual(self.client.post(f'/plans/{2 ** 64}/delete/').status_code, 404)
        self.assertTrue(MealPlan.objects.exists())



class GoalPanelTests(RecipeDataMixin, TestCase):
    """Ціль на сторінці «Раціон» замість окремої вкладки."""

    def setUp(self):
        self.make_recipes()

    def test_goal_tab_is_gone_and_old_links_lead_to_planner(self):
        html = self.client.get('/', {'period': 'week'}).content.decode()
        self.assertNotIn('<span>Ціль</span>', html)
        response = self.client.get('/goal/', {'period': 'week', 'calories': '1800'})
        self.assertRedirects(response, '/?period=week&calories=1800', fetch_redirect_response=False)

    def test_panel_shows_goal_and_is_closed_when_plan_is_fine(self):
        html = self.client.get('/', {'period': 'week', 'calories': '1800', 'protein_pct': '35', 'fat_pct': '25', 'carbs_pct': '40'}).content.decode()
        self.assertIn('<details class="goal-panel" id="goal">', html)
        self.assertIn('<span>1800 ккал ·</span> <span>Б 35% · Ж 25% · В 40%</span>', html)
        self.assertIn('name="period" value="week"', html)
        self.assertNotIn('name="days"', html)                     # кількість днів — лише для «Свій»
        self.assertIn('≈ 158 г на день', html)                   # 1800 · 35% / 4 ккал = 157.5 г білка

    def test_panel_is_open_when_goal_is_wrong(self):
        html = self.client.get('/', {'protein_pct': '50', 'fat_pct': '30', 'carbs_pct': '40'}).content.decode()
        self.assertIn('<details class="goal-panel" id="goal" open>', html)
        self.assertIn('Разом 120% — має бути 100%', html)

    def test_custom_period_has_days_field(self):
        html = self.client.get('/', {'period': 'custom', 'days': '5'}).content.decode()
        self.assertIn('name="days" min="1" max="31" value="5"', html)

    def test_enter_key_does_not_pick_a_preset(self):
        html = self.client.get('/').content.decode()
        form = html[html.index('class="goal-form"'):]
        self.assertLess(form.index('class="default-submit"'), form.index('name="preset"'))

    def test_guest_preset_button_sets_proportions(self):
        response = self.client.get('/', {'period': 'week', 'calories': '1800', 'variant': '3', 'preset': '1'})
        self.assertRedirects(response, '/?period=week&calories=1800&protein_pct=40&fat_pct=30&carbs_pct=30&variant=3', fetch_redirect_response=False)
        html = self.client.get(response['Location']).content.decode()
        self.assertIn('aria-pressed="true">Більше білка<', html)

    def test_bad_preset_is_ignored(self):
        for bad in ('9', '-1', 'x', '²', ''):
            with self.subTest(preset=bad):
                response = self.client.get('/', {'calories': '1800', 'protein_pct': '30', 'fat_pct': '30', 'carbs_pct': '40', 'preset': bad})
                self.assertEqual(response.status_code, 302)
                self.assertIn('protein_pct=30', response['Location'])
                self.assertNotIn('preset', response['Location'])

    def test_account_preset_button_saves_goal(self):
        self.client.force_login(make_account())
        data = {'period': 'day', 'calories': '2200', 'protein_pct': '30', 'fat_pct': '30', 'carbs_pct': '40', 'preset': '2'}
        response = self.client.post(reverse('goal_save'), data)
        self.assertRedirects(response, '/?period=day&calories=2200&protein_pct=35&fat_pct=40&carbs_pct=25', fetch_redirect_response=False)
        self.assertEqual(Profile.objects.get().fat_pct, 40)

    def test_shopping_error_links_to_goal_panel(self):
        html = self.client.get('/shopping/', {'protein_pct': '90'}).content.decode()
        self.assertIn('href="/?protein_pct=90#goal"', html)


class ProductionSettingsTests(RecipeDataMixin, TestCase):
    """Етап 13.4: налаштування для сервера, мова, адреса за проксі, сторінки помилок."""

    def run_manage(self, *args, **env):
        """Запускає manage.py окремим процесом з іншими змінними середовища (налаштування читаються при старті)."""
        full_env = {**os.environ, 'DJANGO_DEBUG': '', 'DJANGO_SECRET_KEY': '', **env}
        return subprocess.run(
            [sys.executable, 'manage.py', *args], cwd=settings.BASE_DIR, env=full_env,
            capture_output=True, text=True, timeout=60,
        )

    def test_server_refuses_to_start_without_secret_key(self):
        result = self.run_manage('check')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Задай DJANGO_SECRET_KEY', result.stderr)

    def test_deploy_check_is_clean(self):
        result = self.run_manage(
            'check', '--deploy', '--fail-level', 'WARNING',
            DJANGO_SECRET_KEY='test-' + 'x' * 60 + '-not-a-real-key-but-long-enough',
            DJANGO_ALLOWED_HOSTS='ettino.example.com', DJANGO_CSRF_TRUSTED_ORIGINS='https://ettino.example.com',
            DJANGO_BEHIND_PROXY='1', DJANGO_CONTACT_EMAIL='support@example.com', DJANGO_EMAIL_HOST='smtp.example.com',
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn('no issues', result.stdout)

    def test_client_ip_behind_proxy_takes_the_address_added_by_proxy(self):
        request = RequestFactory().get('/', REMOTE_ADDR='127.0.0.1', HTTP_X_FORWARDED_FOR='6.6.6.6, 203.0.113.7')
        with self.settings(BEHIND_PROXY=True):
            self.assertEqual(login_limits.client_ip(request), '203.0.113.7')     # 6.6.6.6 міг вписати сам відвідувач
        with self.settings(BEHIND_PROXY=False):
            self.assertEqual(login_limits.client_ip(request), '127.0.0.1')       # без проксі заголовку не віримо
        with self.settings(BEHIND_PROXY=True):
            self.assertEqual(login_limits.client_ip(RequestFactory().get('/', REMOTE_ADDR='10.0.0.1')), '10.0.0.1')

    def test_numbers_in_svg_and_styles_keep_a_dot(self):
        self.make_recipes()
        html = self.client.get('/', {'period': 'week', 'calories': '1850'}).content.decode()
        self.assertIn('class="macro-bar"', html)
        broken = re.findall(r'(?:style|d|stroke-dasharray|stroke-dashoffset)="[^"]*\d,\d[^"]*"', html)
        self.assertEqual(broken, [])
        self.assertRegex(html, r'style="width: \d+(\.\d+)?%"')

    def test_django_speaks_ukrainian(self):
        self.assertEqual(settings.LANGUAGE_CODE, 'uk')
        html = self.client.get(reverse('login')).content.decode()
        self.assertIn('lang="uk"', html)

    def test_friendly_404_page(self):
        response = self.client.get('/nope/')
        self.assertEqual(response.status_code, 404)
        self.assertContains(response, 'Такої сторінки немає', status_code=404)


class PrivacyTests(TestCase):
    """Етап 13.8: сторінка «Приватність» і посилання на неї."""

    def test_privacy_page_is_open_to_everyone(self):
        response = self.client.get(reverse('privacy'))
        self.assertContains(response, 'Що ми зберігаємо')
        self.assertContains(response, 'Видалити акаунт')

    def test_contact_email_comes_from_settings(self):
        with self.settings(CONTACT_EMAIL='support@example.com'):
            self.assertContains(self.client.get(reverse('privacy')), 'href="mailto:support@example.com"')
        with self.settings(CONTACT_EMAIL=''):
            self.assertNotContains(self.client.get(reverse('privacy')), 'mailto:')

    def test_numbers_on_page_match_real_limits(self):
        html = self.client.get(reverse('privacy')).content.decode()
        self.assertIn(f'найдовше {settings.SESSION_COOKIE_AGE // 86400} днів', html)
        self.assertIn(f'{login_limits.LOCKOUT_SECONDS // 60} хвилин', html)

    def test_footer_and_register_page_link_to_privacy(self):
        link = f'href="{reverse("privacy")}"'
        self.assertContains(self.client.get(reverse('planner')), link)
        self.assertContains(self.client.get(reverse('register')), link)

    def test_pages_load_nothing_from_other_sites(self):
        """Шрифт лежить у проєкті: сторінки не звертаються до Google чи інших чужих серверів."""
        html = self.client.get(reverse('planner')).content.decode()
        self.assertNotIn('googleapis', html)
        self.assertEqual(re.findall(r'<(?:link|script)[^>]+(?:href|src)="https?://[^"]+"', html), [])
        self.assertIn('nutrition/fonts/onest-cyrillic.woff2', html)
        css = (settings.BASE_DIR / 'nutrition/static/nutrition/style.css').read_text(encoding='utf-8')
        for name in re.findall(r"url\('fonts/([^']+)'\)", css):
            self.assertTrue((settings.BASE_DIR / 'nutrition/static/nutrition/fonts' / name).exists(), name)

    def test_deploy_check_wants_contact_email(self):
        with self.settings(CONTACT_EMAIL=''):
            self.assertEqual([w.id for w in checks.contact_email_check(None)], ['nutrition.W001'])
        with self.settings(CONTACT_EMAIL='support@example.com'):
            self.assertEqual(checks.contact_email_check(None), [])


class BrandTests(TestCase):
    """Логотип Ettino: напис у меню, значок вкладки й іконка для телефона."""

    def test_menu_shows_logo_with_name_for_screen_readers(self):
        html = self.client.get(reverse('planner')).content.decode()
        self.assertIn('class="brand-word"', html)
        self.assertIn('aria-label="Ettino"', html)

    def test_tab_and_phone_icons_are_linked_and_exist(self):
        html = self.client.get(reverse('planner')).content.decode()
        for name in ('favicon.svg', 'apple-touch-icon.png'):
            self.assertIn(f'nutrition/{name}', html)
            self.assertTrue((settings.BASE_DIR / 'nutrition/static/nutrition' / name).exists(), name)


class PwaTests(TestCase):
    """PWA: маніфест для встановлення, service worker і сторінка «Нема інтернету»."""

    def service_worker_config(self, response):
        """Налаштування, які Django підставив у sw.js (рядок const CONFIG = {...};)."""
        match = re.search(r'^const CONFIG = (.*);$', response.content.decode(), re.MULTILINE)
        return json.loads(match.group(1))

    def test_manifest_describes_app_and_icons_exist(self):
        response = self.client.get(reverse('manifest'))
        self.assertEqual(response['Content-Type'], 'application/manifest+json')
        manifest = json.loads(response.content)
        self.assertEqual((manifest['name'], manifest['start_url'], manifest['display']), ('Ettino', '/', 'standalone'))
        purposes = set()
        for icon in manifest['icons']:
            path = finders.find(icon['src'].removeprefix(settings.STATIC_URL).lstrip('/'))
            self.assertIsNotNone(path, icon['src'])
            with open(path, 'rb') as file:
                width, height = struct.unpack('>II', file.read(24)[16:24])   # розмір PNG записано в заголовку IHDR
            self.assertEqual(f'{width}x{height}', icon['sizes'], icon['src'])
            purposes.add(icon['purpose'])
        self.assertEqual(purposes, {'any', 'maskable'})

    def test_every_page_links_manifest_and_registers_service_worker(self):
        html = self.client.get(reverse('planner')).content.decode()
        self.assertIn(f'rel="manifest" href="{reverse("manifest")}"', html)
        self.assertIn('name="theme-color"', html)
        self.assertIn('viewport-fit=cover', html)
        self.assertIn(f'data-service-worker="{reverse("service_worker")}"', html)

    def test_service_worker_lives_in_site_root_and_is_always_rechecked(self):
        response = self.client.get(reverse('service_worker'))
        self.assertEqual(reverse('service_worker'), '/sw.js')
        self.assertTrue(response['Content-Type'].startswith('application/javascript'))
        self.assertEqual(response['Cache-Control'], 'no-cache')

    def test_precached_files_exist(self):
        """Якщо хоч одного файлу нема, браузер не встановить service worker узагалі."""
        config = self.service_worker_config(self.client.get(reverse('service_worker')))
        self.assertIn(config['offline'], config['precache'])
        for url in config['precache']:
            if url.startswith(settings.STATIC_URL) or url.startswith('/' + settings.STATIC_URL):
                self.assertIsNotNone(finders.find(url.split(settings.STATIC_URL, 1)[1]), url)
        self.assertEqual(self.client.get(config['offline']).status_code, 200)

    def test_only_plan_pages_are_kept_offline_and_auth_clears_them(self):
        config = self.service_worker_config(self.client.get(reverse('service_worker')))
        self.assertIn(reverse('planner'), config['pages'])
        self.assertIn(reverse('shopping'), config['pages'])
        for private in ('login', 'account', 'silpo_prices', 'silpo_cart', 'password_reset'):
            self.assertNotIn(reverse(private), config['pages'], private)
        self.assertFalse(any(page.startswith('/admin') for page in config['pages']))
        for name in ('login', 'logout', 'register', 'delete_account'):
            self.assertIn(reverse(name), config['clearOn'], name)

    def test_cache_version_follows_static_files(self):
        """Інший файл стилів (на сервері — інший хеш у назві) → нова версія кешу, і старий кеш стирається."""
        version = pwa_views.service_worker_config()['version']
        with patch.object(pwa_views, 'PRECACHE_STATIC', pwa_views.PRECACHE_STATIC + ['nutrition/icon-192.png']):
            self.assertNotEqual(pwa_views.service_worker_config()['version'], version)

    def test_offline_page_explains_and_links_to_plan(self):
        html = self.client.get(reverse('offline')).content.decode()
        self.assertIn('Нема інтернету', html)
        self.assertIn(f'href="{reverse("planner")}"', html)

    def test_pwa_addresses_accept_only_reading(self):
        with self.assertLogs('django.request', 'WARNING'):   # Django пише 405 у журнал — тут це очікувано
            for name in ('manifest', 'service_worker', 'offline'):
                self.assertEqual(self.client.post(reverse(name)).status_code, 405, name)


class DeleteAccountTests(TestCase):
    """Етап 13.8: видалення акаунта разом з усіма його даними."""
    PASSWORD = 'Smachnyi-borshch-42'

    def setUp(self):
        cache.clear()
        self.user = make_account()
        self.other = make_account('other@example.com')
        plan_fields = dict(period='day', days_count=1, calories=2000, protein_pct=30, fat_pct=30, carbs_pct=40)
        MealPlan.objects.create(name='Мій', owner=self.user, **plan_fields)
        MealPlan.objects.create(name='Чужий', owner=self.other, **plan_fields)
        Profile.objects.create(user=self.user, period='day', days=1, calories=1800, protein_pct=30, fat_pct=30, carbs_pct=40)
        BoughtList.objects.create(user=self.user, key='q:period=day', product_ids=[1])
        BoughtList.objects.create(user=self.other, key='q:period=day', product_ids=[2])
        self.client.force_login(self.user)

    def delete(self, password=None):
        return self.client.post(reverse('delete_account'), {'password': self.PASSWORD if password is None else password})

    def test_guest_is_sent_to_login(self):
        self.client.logout()
        response = self.client.get(reverse('delete_account'))
        self.assertRedirects(response, f"{reverse('login')}?next={reverse('delete_account')}", fetch_redirect_response=False)

    def test_profile_links_to_deletion(self):
        self.assertContains(self.client.get(reverse('account')), f'href="{reverse("delete_account")}"')

    def test_confirm_page_lists_what_disappears(self):
        response = self.client.get(reverse('delete_account'))
        self.assertContains(response, 'збережені раціони <span class="num">(1)</span>')
        self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())   # сама сторінка нічого не видаляє

    def test_right_password_deletes_account_and_all_its_data(self):
        session = self.client.session
        session[silpo.TOKENS_KEY] = {'access_token': 'secret'}
        session.save()
        response = self.delete()
        self.assertRedirects(response, reverse('planner'), fetch_redirect_response=False)
        self.assertFalse(get_user_model().objects.filter(pk=self.user.pk).exists())
        self.assertFalse(MealPlan.objects.filter(name='Мій').exists())
        self.assertFalse(Profile.objects.filter(user_id=self.user.pk).exists())
        self.assertFalse(BoughtList.objects.filter(user_id=self.user.pk).exists())
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertNotIn(silpo.TOKENS_KEY, self.client.session)
        self.assertContains(self.client.get(reverse('planner')), 'Акаунт і всі його дані видалено.')

    def test_other_accounts_stay_untouched(self):
        self.delete()
        self.assertTrue(get_user_model().objects.filter(pk=self.other.pk).exists())
        self.assertTrue(MealPlan.objects.filter(name='Чужий', owner=self.other).exists())
        self.assertTrue(BoughtList.objects.filter(user=self.other).exists())

    def test_wrong_or_empty_password_deletes_nothing(self):
        for password in ('wrong-password', ''):
            response = self.delete(password)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())
        self.assertContains(self.delete('wrong-password'), 'Пароль не підходить.')
        self.assertContains(self.delete(''), 'Вкажи пароль.')

    def test_get_does_not_delete(self):
        self.client.get(reverse('delete_account'), {'password': self.PASSWORD})
        self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())

    def test_password_guessing_here_is_limited_like_login(self):
        for _ in range(login_limits.EMAIL_FAILURE_LIMIT):
            self.delete('wrong-password')
        response = self.delete()          # навіть правильний пароль не допомагає, поки діє блокування
        self.assertContains(response, login_limits.LOCKOUT_MESSAGE)
        self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())


class PasswordResetTests(TestCase):
    """Відновлення пароля поштою: лист з одноразовим посиланням → новий пароль → вхід."""
    OLD = 'Smachnyi-borshch-42'
    NEW = 'Novyi-vareny-kartopli-7'

    def setUp(self):
        cache.clear()
        self.user = make_account()

    def request_reset(self, email='cook@example.com', **extra):
        return self.client.post(reverse('password_reset'), {'email': email}, **extra)

    def link_from_email(self, message=None):
        message = message or mail.outbox[-1]
        return re.search(r'https?://testserver(/accounts/reset/\S+/)', message.body).group(1)

    def test_login_page_links_to_reset(self):
        self.assertContains(self.client.get(reverse('login')), f'href="{reverse("password_reset")}"')

    def test_existing_account_gets_a_letter_with_link(self):
        response = self.request_reset('  Cook@Example.COM ')
        self.assertRedirects(response, reverse('password_reset_sent'), fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['cook@example.com'])
        self.assertEqual(message.subject, 'Відновлення пароля — Ettino')
        self.assertIn('Посилання діє 60 хвилин', message.body)
        self.assertNotIn('&amp;', message.body)          # текстовий лист без HTML-екранування
        self.link_from_email(message)

    def test_unknown_email_looks_the_same_but_sends_nothing(self):
        response = self.request_reset('nobody@example.com')
        self.assertRedirects(response, reverse('password_reset_sent'), fetch_redirect_response=False)
        self.assertEqual(mail.outbox, [])

    def test_sent_page_says_how_long_link_works(self):
        self.assertContains(self.client.get(reverse('password_reset_sent')), '<span class="num">60</span> хвилин')

    def test_full_reset_logs_in_with_new_password(self):
        self.request_reset()
        response = self.client.get(self.link_from_email())
        set_password_url = response.url                     # ключ з адреси переїхав у сесію
        self.assertNotIn(mail.outbox[0].body.split('/')[-2], set_password_url)
        self.assertContains(self.client.get(set_password_url), 'Новий пароль')
        response = self.client.post(set_password_url, {'new_password1': self.NEW, 'new_password2': self.NEW})
        self.assertRedirects(response, reverse('planner'), fetch_redirect_response=False)
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.NEW))
        self.assertContains(self.client.get(reverse('planner')), 'Пароль змінено, вхід виконано.')

    def test_link_works_only_once(self):
        self.request_reset()
        link = self.link_from_email()
        url = self.client.get(link).url
        self.client.post(url, {'new_password1': self.NEW, 'new_password2': self.NEW})
        self.client.logout()
        response = self.client.get(link, follow=True)
        self.assertContains(response, 'Посилання не діє')

    def test_link_expires(self):
        self.request_reset()
        link = self.link_from_email()
        later = datetime.now() + timedelta(seconds=settings.PASSWORD_RESET_TIMEOUT + 60)
        with patch('django.contrib.auth.tokens.PasswordResetTokenGenerator._now', return_value=later):
            self.assertContains(self.client.get(link, follow=True), 'Посилання не діє')

    def test_broken_link_is_rejected(self):
        self.assertContains(self.client.get('/accounts/reset/MQ/abc-123/', follow=True), 'Посилання не діє')

    def test_weak_or_mismatched_password_is_refused(self):
        self.request_reset()
        url = self.client.get(self.link_from_email()).url
        response = self.client.post(url, {'new_password1': '12345678', 'new_password2': '12345678'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-invalid')
        response = self.client.post(url, {'new_password1': self.NEW, 'new_password2': self.NEW + 'x'})
        self.assertContains(response, 'Паролі не збігаються.')
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.OLD))

    def test_other_browsers_are_logged_out_after_reset(self):
        other_browser = Client()
        other_browser.force_login(self.user)
        self.request_reset()
        url = self.client.get(self.link_from_email()).url
        self.client.post(url, {'new_password1': self.NEW, 'new_password2': self.NEW})
        response = other_browser.get(reverse('plan_list'))
        self.assertEqual(response.status_code, 302)          # старий вхід більше не діє → на сторінку входу
        self.assertIn(reverse('login'), response.url)

    def test_reset_clears_login_lockout(self):
        for _ in range(login_limits.EMAIL_FAILURE_LIMIT):
            login_limits.record_login_failure('cook@example.com', '127.0.0.1')
        self.request_reset()
        url = self.client.get(self.link_from_email()).url
        self.client.post(url, {'new_password1': self.NEW, 'new_password2': self.NEW})
        self.assertFalse(login_limits.login_blocked('cook@example.com', '10.0.0.9'))

    def test_too_many_letters_to_one_email_are_refused(self):
        for _ in range(login_limits.RESET_EMAIL_LIMIT):
            self.request_reset()
        response = self.request_reset()
        self.assertContains(response, login_limits.RESET_LIMIT_MESSAGE)
        self.assertEqual(len(mail.outbox), login_limits.RESET_EMAIL_LIMIT)

    def test_limit_counts_unknown_emails_too(self):
        """Інакше за тим, де з'являється обмеження, можна було б вгадати, які пошти зареєстровані."""
        for _ in range(login_limits.RESET_EMAIL_LIMIT):
            self.request_reset('nobody@example.com')
        self.assertContains(self.request_reset('nobody@example.com'), login_limits.RESET_LIMIT_MESSAGE)

    def test_deploy_check_wants_email_service(self):
        with self.settings(EMAIL_HOST=''):
            self.assertEqual([w.id for w in checks.email_check(None)], ['nutrition.W002'])
        with self.settings(EMAIL_HOST='smtp.example.com'):
            self.assertEqual(checks.email_check(None), [])


class EnergyFormulaTests(SimpleTestCase):
    """Формула Міффліна — Сан-Жеора на прикладах, які легко перерахувати вручну."""

    def test_basal_metabolic_rate(self):
        # 10×80 + 6,25×180 − 5×30 + 5 = 800 + 1125 − 150 + 5
        self.assertEqual(energy.basal_metabolic_rate('male', 30, 180, 80), 1780)
        # 10×60 + 6,25×165 − 5×25 − 161 = 600 + 1031,25 − 125 − 161
        self.assertEqual(energy.basal_metabolic_rate('female', 25, 165, 60), 1345.25)

    def test_goals_change_maintenance_and_round_to_50(self):
        maintain = energy.daily_norm('male', 30, 180, 80, 'moderate', 'maintain')
        self.assertEqual(maintain['bmr'], 1780)
        self.assertEqual(maintain['maintenance'], 2759)                      # 1780 × 1,55
        self.assertEqual(maintain['target'], 2750)
        self.assertEqual(energy.daily_norm('male', 30, 180, 80, 'moderate', 'lose')['target'], 2350)   # 2759 × 0,85 = 2345
        self.assertEqual(energy.daily_norm('male', 30, 180, 80, 'moderate', 'gain')['target'], 3050)   # 2759 × 1,1 = 3035

    def test_losing_never_goes_below_basal_rate(self):
        # Підставимо «худнути» на 50%: ціль впала б нижче базового обміну
        with patch.object(energy, 'GOALS', (('lose', 'Схуднути', -0.5, 'Більше білка'),)):
            result = energy.daily_norm('female', 25, 165, 60, 'sedentary', 'lose')
        self.assertEqual(result['target'], 1350)                             # 1345,25 → вгору до 50

    def test_warns_when_below_safe_minimum(self):
        small = energy.daily_norm('female', 70, 150, 45, 'sedentary', 'lose')
        self.assertTrue(small['below_safe_minimum'])
        self.assertFalse(energy.daily_norm('male', 30, 180, 80, 'moderate', 'lose')['below_safe_minimum'])


class CalorieNormPageTests(TestCase):
    """Сторінка калькулятора, збереження результату в профіль і посилання на неї."""
    DATA = {'sex': 'male', 'age': '30', 'height': '180', 'weight': '80', 'activity': 'moderate', 'goal': 'lose'}

    def setUp(self):
        self.user = make_account()

    def calculate(self, **changes):
        return self.client.post(reverse('calorie_norm'), {**self.DATA, **changes})

    def test_empty_calculator_opens_for_guests(self):
        response = self.client.get(reverse('calorie_norm'))
        self.assertContains(response, 'Денна норма')
        self.assertContains(response, 'value="maintain" checked')       # мета за замовчуванням
        self.assertNotContains(response, 'norm-result')

    def test_result_shows_norm_and_links_to_planner(self):
        response = self.calculate()
        self.assertContains(response, '2350 <span>ккал на день</span>')
        self.assertContains(response, '1780 ккал')
        self.assertContains(response, '−409 ккал')
        self.assertContains(response, 'Пропорція «Більше білка»')
        self.assertContains(response, 'href="/?calories=2350&amp;protein_pct=40&amp;fat_pct=30&amp;carbs_pct=30"')
        self.assertContains(response, 'Увійти, щоб зберегти')           # гість зберегти не може

    def test_decimal_weight_and_form_keeps_answers(self):
        response = self.calculate(weight='72.5')
        self.assertContains(response, 'value="72.5"')
        self.assertContains(response, 'value="moderate" checked')

    def test_body_data_is_not_in_the_address(self):
        """Вага, зріст, вік і стать ідуть лише POST-ом: в адресах сторінки (посилання, форми) їх нема."""
        html = self.calculate().content.decode()
        self.assertIn('method="post" action="/norm/#result"', html)
        self.assertEqual(re.findall(r'(?:href|action)="[^"]*[?&](?:weight|height|age|sex)=', html), [])

    def test_errors_are_explained(self):
        response = self.client.post(reverse('calorie_norm'), {'age': '15', 'height': 'abc', 'weight': '500'})
        self.assertContains(response, 'Обери стать')
        self.assertContains(response, 'Від 18 до 100 років.')
        self.assertContains(response, 'Потрібне число.')
        self.assertContains(response, 'Від 30 до 300 кг.')
        self.assertNotContains(response, 'norm-result')

    def test_save_keeps_only_the_result(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse('norm_save'), self.DATA)
        self.assertRedirects(response, reverse('account'), fetch_redirect_response=False)
        norm = DailyNorm.objects.get(user=self.user)
        self.assertEqual((norm.calories, norm.maintenance, norm.goal), (2350, 2759, 'lose'))
        field_names = {field.name for field in DailyNorm._meta.get_fields()}
        self.assertFalse({'weight', 'height', 'age', 'sex', 'activity'} & field_names)

    def test_save_form_resends_the_same_answers(self):
        self.client.force_login(self.user)
        html = self.calculate(weight='72.5').content.decode()
        save_form = html.split(f'action="{reverse("norm_save")}"')[1].split('</form>')[0]
        for name, value in {**self.DATA, 'weight': '72.5'}.items():
            self.assertIn(f'name="{name}" value="{value}"', save_form)

    def test_saving_again_replaces_the_norm(self):
        self.client.force_login(self.user)
        self.client.post(reverse('norm_save'), self.DATA)
        self.client.post(reverse('norm_save'), {**self.DATA, 'goal': 'maintain'})
        self.assertEqual(DailyNorm.objects.get(user=self.user).calories, 2750)

    def test_save_needs_login_and_valid_data(self):
        response = self.client.post(reverse('norm_save'), self.DATA)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response.url)
        self.client.force_login(self.user)
        self.client.post(reverse('norm_save'), {**self.DATA, 'age': '5'})
        self.assertFalse(DailyNorm.objects.exists())

    def test_profile_shows_saved_norm(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse('account')), 'Порахувати норму')
        DailyNorm.objects.create(user=self.user, calories=1950, maintenance=2300, goal='lose')
        response = self.client.get(reverse('account'))
        self.assertContains(response, '1950 <span>ккал на день</span>')
        self.assertContains(response, 'Мета — схуднути.')
        self.assertContains(response, '2300')
        self.assertContains(response, 'href="/?calories=1950&amp;protein_pct=40&amp;fat_pct=30&amp;carbs_pct=30"')

    def test_norm_disappears_with_account(self):
        DailyNorm.objects.create(user=self.user, calories=1950, maintenance=2300, goal='lose')
        self.user.delete()
        self.assertFalse(DailyNorm.objects.exists())

    def test_norm_below_planner_minimum_opens_plan_with_minimum(self):
        response = self.calculate(sex='female', age='70', height='150', weight='45', activity='sedentary')
        self.assertContains(response, '900 <span>ккал на день</span>')      # розрахунок показуємо чесно
        self.assertContains(response, 'Раціон складаємо щонайменше на 1200 ккал')
        self.assertContains(response, 'href="/?calories=1200&amp;')
        self.assertContains(response, 'Менше ніж 1200 ккал на день без нагляду лікаря')

    def test_norm_above_planner_maximum_opens_plan_with_maximum(self):
        # 10×150 + 6,25×200 − 5×25 + 5 = 2630; × 1,9 = 4997; × 1,1 = 5496,7 → 5500
        response = self.calculate(age='25', height='200', weight='150', activity='extreme', goal='gain')
        self.assertContains(response, '5500 <span>ккал на день</span>')     # розрахунок показуємо чесно
        self.assertContains(response, 'Раціон складаємо щонайбільше на 5000 ккал')
        self.assertContains(response, 'href="/?calories=5000&amp;')

    def test_planner_refuses_more_than_5000(self):
        response = self.client.get(reverse('planner'), {'calories': '5050'})
        self.assertContains(response, 'Калорії на день мають бути від 1200 до 5000.')
        self.assertContains(self.client.get(reverse('planner')), 'max="5000"')

    def test_planner_refuses_less_than_1200(self):
        response = self.client.get(reverse('planner'), {'calories': '1150'})
        self.assertContains(response, 'Калорії на день мають бути від 1200 до 5000.')
        self.assertContains(self.client.get(reverse('planner')), 'min="1200"')

    def test_goal_panel_links_to_calculator(self):
        self.assertContains(self.client.get(reverse('planner')), f'href="{reverse("calorie_norm")}"')


def macro_percents(totals):
    """Частки калорій від білка, жиру й вуглеводів у відсотках (за 4/9/4 ккал на грам)."""
    calories = totals['protein'] * 4 + totals['fat'] * 9 + totals['carbs'] * 4
    return [totals[key] * kcal * 100 / calories for key, kcal in (('protein', 4), ('fat', 9), ('carbs', 4))]


class CatalogFileTests(SimpleTestCase):
    """Файл nutrition/data/catalog.json: чи все в ньому зводиться докупи (без бази)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.catalog = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))
        cls.products = {product['name']: product for product in cls.catalog['products']}

    def test_size(self):
        self.assertGreaterEqual(len(self.catalog['recipes']), 100)
        self.assertEqual(len(self.products), len(self.catalog['products']))            # назви продуктів не повторюються
        self.assertEqual(len({r['name'] for r in self.catalog['recipes']}), len(self.catalog['recipes']))

    def test_every_ingredient_is_a_known_product_with_sane_grams(self):
        for recipe in self.catalog['recipes']:
            with self.subTest(recipe=recipe['name']):
                self.assertTrue(recipe['meals'])
                self.assertLessEqual(set(recipe['meals']), {'breakfast', 'lunch', 'dinner', 'snack'})
                self.assertLessEqual(set(recipe['ingredients']), set(self.products))
                self.assertTrue(all(0 < grams <= 500 for grams in recipe['ingredients'].values()))

    def test_cooking_steps_mention_every_ingredient(self):
        """Рецепт є в кожної страви: згадано кожен її продукт, і лише її продукти; є час і хоча б два кроки."""
        for recipe in self.catalog['recipes']:
            with self.subTest(recipe=recipe['name']):
                self.assertGreaterEqual(len(recipe['steps']), 2)
                self.assertTrue(5 <= recipe['minutes'] <= 240)
                mentioned = STEP_AMOUNT.findall(' '.join(recipe['steps']))
                self.assertEqual(sorted(mentioned), sorted(recipe['ingredients']))      # кожен рівно один раз
                self.assertFalse(any('\n' in step for step in recipe['steps']))
                # де починати треба заздалегідь, там рівно одна підкреслена дія; «на ніч» без підкреслення не буває
                if recipe.get('salad'):                                 # салат додаємо лише до обіду чи вечері
                    self.assertLessEqual(set(recipe['meals']), {'lunch', 'dinner'})
                ahead = STEP_AHEAD.findall(' '.join(recipe['steps']))
                self.assertEqual(len(ahead), 1 if recipe.get('ahead') else 0)
                self.assertNotIn('на ніч', STEP_AHEAD.sub('', ' '.join(recipe['steps'])))

    def test_removed_recipes_are_not_in_the_catalog(self):
        self.assertFalse(set(self.catalog['removed_recipes']) & {recipe['name'] for recipe in self.catalog['recipes']})

    def test_products_have_source_search_and_color(self):
        for product in self.catalog['products']:
            with self.subTest(product=product['name']):
                self.assertIsInstance(product['fdc_id'], int)
                self.assertTrue(product['silpo_search'])
                self.assertRegex(product['color'], r'^#[0-9A-F]{6}$')

    def test_calories_agree_with_macros(self):
        """Ловить описки в числах: калорії мають приблизно дорівнювати 4×Б + 9×Ж + 4×В."""
        for product in self.catalog['products']:
            estimate = product['proteins'] * 4 + product['fats'] * 9 + product['carbs'] * 4
            with self.subTest(product=product['name']):
                self.assertLessEqual(abs(estimate - product['calories']), max(20, product['calories'] * 0.2))

    def test_every_product_is_used(self):
        used = {name for recipe in self.catalog['recipes'] for name in recipe['ingredients']}
        self.assertEqual(set(self.products) - used, set())


class CatalogGroupTests(SimpleTestCase):
    """Групи в каталозі: забута позначка означала б, що заборона пропустить продукт."""

    def test_every_product_is_in_the_right_groups(self):
        products = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))['products']
        got = {group.code: {item['name'] for item in products if group.code in item.get('groups', [])} for group in food.GROUPS}
        self.assertEqual(got, {
            'meat': {'куряче філе', 'курячі стегна', 'куряча печінка', 'філе індички', 'свинина нежирна', 'яловичина нежирна',
                     'фарш свино-яловичий'},
            'fish': {'минтай', 'хек', 'лосось', 'оселедець', 'скумбрія', 'тунець консервований', 'креветки'},
            'dairy': {'бринза', 'грецький йогурт', 'йогурт', 'кефір', 'масло вершкове', 'молоко', 'моцарела', 'сир кисломолочний',
                      'сир твердий', 'сметана', 'темний шоколад'},
            'gluten': {'борошно', 'булгур', 'вівсянка', 'лаваш', 'паста', 'перловка', 'соєвий соус', 'хліб', 'хлібці житні'},
            'nuts': {'арахісова паста', 'волоські горіхи', 'мигдаль'},
        })
        # новий продукт: додай його сюди, якщо він без груп, або вище — у групу
        self.assertEqual(len(products), 82)


class LoadCatalogTests(TestCase):
    """Команда load_catalog: заносить каталог, повторно — без дублів, ціни й страви з адмінки не чіпає."""

    def test_loads_everything(self):
        out = io.StringIO()
        call_command('load_catalog', stdout=out)
        catalog = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))
        self.assertEqual(Product.objects.count(), len(catalog['products']))
        self.assertEqual(Recipe.objects.count(), len(catalog['recipes']))
        self.assertIn(f"Страви: нових {len(catalog['recipes'])}", out.getvalue())
        borshch = Recipe.objects.get(name='Борщ із яловичиною')
        self.assertEqual((borshch.for_breakfast, borshch.for_lunch, borshch.for_dinner), (False, True, True))
        self.assertEqual(borshch.ingredients.get(product__name='буряк').grams, 100)

    def test_second_run_changes_nothing_and_keeps_prices_and_own_recipes(self):
        load_catalog()
        beet = Product.objects.get(name='буряк')
        beet.price = 23.5
        beet.save()
        own = Recipe.objects.create(name='Моя страва з адмінки')
        borshch = Recipe.objects.get(name='Борщ із яловичиною')
        borshch.ingredients.filter(product__name='сметана').delete()     # хтось поміняв страву в адмінці
        counts = (Product.objects.count(), Recipe.objects.count(), RecipeIngredient.objects.count())

        catalog = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))
        self.assertEqual(load_catalog(), {'products': (0, len(catalog['products'])), 'recipes': (0, len(catalog['recipes']))})
        self.assertEqual((Product.objects.count(), Recipe.objects.count(), RecipeIngredient.objects.count()),
                         (counts[0], counts[1], counts[2] + 1))                     # сметана повернулась
        self.assertEqual(float(Product.objects.get(name='буряк').price), 23.5)
        self.assertTrue(Recipe.objects.filter(pk=own.pk).exists())

    def test_removed_recipes_disappear_from_the_database(self):
        removed = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))['removed_recipes']
        for name in removed:
            Recipe.objects.create(name=name)
        load_catalog()
        self.assertFalse(Recipe.objects.filter(name__in=removed).exists())

    def test_loads_cooking_steps(self):
        load_catalog()
        syrnyky = Recipe.objects.get(name='Сирники зі сметаною')
        self.assertEqual(syrnyky.minutes, 25)
        self.assertEqual(len(syrnyky.steps.splitlines()), 6)
        self.assertFalse(syrnyky.start_ahead)
        self.assertTrue(Recipe.objects.get(name='Чіа-пудинг з ягодами').start_ahead)
        self.assertFalse(Recipe.objects.filter(steps='').exists())

    def test_broken_catalog_changes_nothing(self):
        broken = {'products': [], 'recipes': [{'name': 'Страва', 'meals': ['lunch'], 'ingredients': {'невідоме': 100}}]}
        with tempfile.NamedTemporaryFile('w', suffix='.json', encoding='utf-8') as file:
            json.dump(broken, file)
            file.flush()
            with self.assertRaisesMessage(CommandError, 'нема продуктів'):
                call_command('load_catalog', path=file.name, stdout=io.StringIO())
        self.assertFalse(Recipe.objects.exists())


class CookingStepsTests(TestCase):
    """«Рецепт»: грами в кроках — з порції людини, у підібраному й у збереженому раціоні."""

    @classmethod
    def setUpTestData(cls):
        cls.rice = Product.objects.create(name='рис', calories=360, proteins=7, fats=1, carbs=79)
        cls.egg = Product.objects.create(name='яйце', calories=143, proteins=12.6, fats=9.5, carbs=0.7, unit='pc', grams_per_piece=60)
        cls.recipe = Recipe.objects.create(name='Рис із яйцем', minutes=20, steps='Промий рис [рис].\n\nДодай яйце [яйце] і <сіль>.')
        RecipeIngredient.objects.create(recipe=cls.recipe, product=cls.rice, grams=80)
        RecipeIngredient.objects.create(recipe=cls.recipe, product=cls.egg, grams=60)

    def test_steps_use_grams_and_pieces_of_the_portion(self):
        meal = [{'product': self.rice, 'grams': 95.6}, {'product': self.egg, 'grams': 121}]
        self.assertEqual(self.recipe.steps_for(meal), ['Промий рис (96\xa0г).', 'Додай яйце (121\xa0г, ≈\xa02\xa0шт) і &lt;сіль&gt;.'])

    def test_cooking_time_in_words(self):
        for minutes, words in ((25, '25 хв'), (60, '1 год'), (110, '1 год 50 хв'), (None, '')):
            self.assertEqual(Recipe(minutes=minutes).cooking_time(), words)

    def test_product_missing_from_the_portion_leaves_no_brackets(self):
        self.assertEqual(self.recipe.steps_for([{'product': self.rice, 'grams': 50}])[1], 'Додай яйце і &lt;сіль&gt;.')

    def test_planner_shows_steps_with_the_same_grams_as_the_composition(self):
        response = self.client.get(reverse('planner'), {'calories': 2000})
        meal = response.context['view']['chosen']
        grams = next(item['grams'] for item in meal['dishes'][0]['items'] if item['name'] == 'рис')
        self.assertContains(response, '<span>Рецепт</span>')
        self.assertContains(response, f'Промий рис ({grams:.0f}\xa0г).')
        self.assertContains(response, '&lt;сіль&gt;')

    def test_saved_plan_shows_steps_and_survives_removal_of_the_recipe(self):
        user = make_account()
        self.client.force_login(user)
        choices = views.read_choices({'calories': '2000'})
        plan = plans.save_plan('Мій', choices, views.build_plan_days(choices), owner=user)
        url = reverse('plan_detail', args=[plan.pk])
        self.assertContains(self.client.get(url), '<span>Рецепт</span>')
        self.recipe.delete()
        response = self.client.get(url)
        self.assertContains(response, 'Рис із яйцем')
        self.assertNotContains(response, '<span>Рецепт</span>')

    def test_products_are_folded_with_the_total_weight(self):
        response = self.client.get(reverse('planner'), {'calories': 2000})
        meal = response.context['view']['chosen']
        self.assertAlmostEqual(meal['grams'], sum(item['grams'] for item in meal['dishes'][0]['items']))
        self.assertContains(response, f"разом {meal['grams']:.0f} г")
        self.assertNotRegex(response.content.decode(), r'<details class="fold[^>]* open')      # спершу все згорнуто

    def test_ahead_action_is_underlined_with_its_grams(self):
        self.recipe.steps = '*Замочи рис [рис] на ніч*. <b>Звари</b>.'
        self.assertEqual(
            self.recipe.steps_for([{'product': self.rice, 'grams': 50}]),
            ['<strong class="ahead">Замочи рис (50\xa0г) на ніч</strong>. &lt;b&gt;Звари&lt;/b&gt;.'],
        )

    def test_says_when_to_start_ahead(self):
        self.assertNotContains(self.client.get(reverse('planner')), 'почни заздалегідь')
        Recipe.objects.update(start_ahead=True)
        self.assertContains(self.client.get(reverse('planner')), '20 хв · почни заздалегідь')

    def test_dish_without_steps_has_no_cooking_block(self):
        Recipe.objects.update(steps='')
        self.assertNotContains(self.client.get(reverse('planner')), '<span>Рецепт</span>')


class CatalogPlanQualityTests(TestCase):
    """Раціони з повного каталогу: влучають у пропорції, різноманітні й складаються швидко."""

    @classmethod
    def setUpTestData(cls):
        load_catalog()

    def build(self, protein, fat, carbs, calories=2000, period='week', days=None, variant=0):
        choices = views.read_choices({
            'period': period, 'days': days, 'calories': str(calories),
            'protein_pct': str(protein), 'fat_pct': str(fat), 'carbs_pct': str(carbs), 'variant': str(variant),
        })
        return views.build_plan_days(choices)

    def test_enough_dishes_for_every_meal(self):
        self.assertGreaterEqual(Recipe.objects.filter(for_breakfast=True).count(), 30)
        self.assertGreaterEqual(Recipe.objects.filter(for_lunch=True).count(), 60)
        self.assertGreaterEqual(Recipe.objects.filter(for_dinner=True).count(), 60)
        self.assertGreaterEqual(Recipe.objects.filter(for_snack=True).count(), 20)

    def test_every_preset_hits_its_proportion(self):
        """Раніше «Більше білка» давало 32/31/37 замість 40/30/30: бракувало білкових страв без гарніру.

        З перекусами допуск ширший: страв, порція яких вийшла б понад 1 кг, не беремо, а це трохи коштує точності.
        """
        for name, protein, fat, carbs in views.PRESETS:
            for calories, delta in ((1600, 1.5), (2500, 2.5)):
                for variant in (0, 1):
                    with self.subTest(preset=name, calories=calories, variant=variant):
                        got = macro_percents(period_totals(self.build(protein, fat, carbs, calories, variant=variant)))
                        for want, actual in zip((protein, fat, carbs), got):
                            self.assertAlmostEqual(actual, want, delta=delta)

    def test_big_calories_get_snacks_and_no_huge_portions(self):
        """На 3000 ккал три прийоми важили б до 1,7 кг; з перекусами й межею — основний прийом до 1 кг, перекус до 500 г.
        Так і на найбільших калоріях, які дозволяє раціон (MAX_DAY_CALORIES)."""
        for name, protein, fat, carbs in views.PRESETS:
            for calories in (3000, planner.MAX_DAY_CALORIES):
                with self.subTest(preset=name, calories=calories):
                    for day in self.build(protein, fat, carbs, calories):
                        self.assertEqual(len(day['day']), 5)
                        for meal in day['day']:
                            limit = planner.HARD_SNACK_GRAMS if meal['name'] in planner.SNACKS else planner.HARD_MEAL_GRAMS
                            self.assertLessEqual(sum(item['grams'] for item in meal['meal']), limit, meal['recipe_name'])

    def test_week_is_varied(self):
        for name, protein, fat, carbs in views.PRESETS:
            with self.subTest(preset=name):
                uses = Counter(meal['recipe_name'] for day in self.build(protein, fat, carbs) for meal in day['day'])
                self.assertGreaterEqual(len(uses), 13)                   # з 21 прийому за тиждень
                self.assertLessEqual(max(uses.values()), 4)

    def test_salad_is_always_a_small_side_next_to_a_main_dish(self):
        """Раніше Олів'є чи Цезар бували цілим обідом на 700–900 г. Тепер салат — 150–250 г поруч з основною стравою."""
        salads = set(Recipe.objects.filter(is_salad=True).values_list('name', flat=True))
        found = 0
        for calories in (1200, 2000, 3000):
            for variant in (0, 1, 2):
                with self.subTest(calories=calories, variant=variant):
                    for day in self.build(30, 30, 40, calories, variant=variant):
                        sides = 0
                        for meal in day['day']:
                            main, *rest = meal['dishes']
                            self.assertNotIn(main['recipe_name'], salads)
                            self.assertAlmostEqual(meal_totals(meal['meal'])['calories'], meal['calories'])
                            for side in rest:
                                sides += 1
                                self.assertIn(side['recipe_name'], salads)
                                grams = sum(item['grams'] for item in side['meal'])
                                self.assertTrue(149.9 <= grams <= 250.1, (side['recipe_name'], grams))
                        self.assertLessEqual(sides, 1)              # два салати за день — забагато
                        found += sides
        self.assertGreater(found, 5)                                # і салати з раціону не зникли

    def test_month_builds_fast(self):
        """Перебір усіх поєднань (34×77×75 на день) складав місяць 45 с; короткі списки — менш ніж за секунду."""
        for calories in (2000, 3000):      # 3000 — з двома перекусами
            with self.subTest(calories=calories):
                start = time.perf_counter()
                self.build(40, 30, 30, calories, period='custom', days='31')
                self.assertLess(time.perf_counter() - start, 5)


class EngineShortlistTests(RecipeDataMixin, TestCase):
    """Короткі списки страв і штраф за надто важку порцію."""

    def setUp(self):
        self.make_recipes()
        self.water = Product.objects.create(name='вода', calories=0, proteins=0, fats=0, carbs=0)

    def test_heavy_portion_penalty(self):
        self.assertEqual(planner.heaviness_penalty(600), 0)
        self.assertAlmostEqual(planner.heaviness_penalty(1000), planner.HEAVY_PENALTY * 2)            # 200 г зайвих

    def test_same_dish_but_lighter_portion_wins(self):
        """Чотири страви точно в ціль 30/30/40, одна розбавлена водою (на прийом вийшло б понад 2 кг).

        За алфавітом розбавлена перша, тож без штрафу вона потрапила б у меню; зі штрафом беремо три компактні.
        """
        Recipe.objects.all().delete()
        for name in ('Третя', 'Четверта', 'Щільна'):
            self.make_recipe(name, 30, 40 / 3, 40)
        watery = self.make_recipe('Водяниста', 30, 40 / 3, 40)
        RecipeIngredient.objects.create(recipe=watery, product=self.water, grams=1000)
        days = build_recipe_period(Recipe.objects.prefetch_related('ingredients__product'), 1, 2000, 0.3, 0.3, 0.4)
        self.assertEqual(sorted(menu(days[0])), ['Третя', 'Четверта', 'Щільна'])

    def test_dish_with_too_heavy_portion_is_not_offered_at_all(self):
        """Навіть без штрафу за вагу страву, якої на прийом вийшло б понад 1 кг, не беремо, якщо є з чого вибрати."""
        Recipe.objects.all().delete()
        for index in range(planner.MIN_CHOICE):
            self.make_recipe(f'Щільна {index}', 30, 40 / 3, 40)
        watery = self.make_recipe('Водяниста', 30, 40 / 3, 40)       # за алфавітом перша
        RecipeIngredient.objects.create(recipe=watery, product=self.water, grams=1000)
        recipes = Recipe.objects.prefetch_related('ingredients__product')
        with patch.object(planner, 'HEAVY_PENALTY', 0):
            days = build_recipe_period(recipes, 3, 2000, 0.3, 0.3, 0.4)
        self.assertNotIn('Водяниста', [name for day in days for name in menu(day)])

    def test_shortlist_keeps_the_richest_dishes(self):
        """Страва, далека від цілі, але найбагатша на білок, лишається в короткому списку: нею можна врівноважити день."""
        for index in range(planner.SHORTLIST + 5):
            self.make_recipe(f'Середня {index}', 30, 13, 40)
        protein_bomb = self.make_recipe('Самий білок', 100, 1, 1)
        recipes = list(Recipe.objects.prefetch_related('ingredients__product'))
        shares = {(recipe,): planner.recipe_shares(recipe) for recipe in recipes}
        targets = {'protein': 0.3, 'fat': 0.3, 'carbs': 0.4}
        options = [(dishes, sum(abs(share[m] - t) for m, t in targets.items())) for dishes, share in shares.items()]
        short = planner.shortlist(options, shares, lambda dishes: 0)
        self.assertEqual(len(short), planner.SHORTLIST)
        self.assertIn((protein_bomb,), short)


class FoodPreferenceTests(TestCase):
    """«Не їм» і «Люблю»: заборонене не з'являється ніде, улюблене трапляється частіше."""

    @classmethod
    def setUpTestData(cls):
        load_catalog()
        cls.ids = {name: str(pk) for name, pk in Product.objects.values_list('name', 'pk')}

    def save(self, ban=(), like=(), query='', follow=False):
        """Надсилає форму «Вподобання»."""
        return self.client.post(reverse('food_save'), {'ban': list(ban), 'like': list(like), 'query': query}, follow=follow)

    def names_in(self, response):
        """Назви страв дня на сторінці раціону."""
        return [dish['name'] for meal in response.context['view']['meals'] for dish in meal['dishes']]

    def assertNoBanned(self, recipe_names, banned):
        """У жодній із цих страв нема забороненого продукту."""
        for recipe in Recipe.objects.filter(name__in=set(recipe_names)).prefetch_related('ingredients__product'):
            for ingredient in recipe.ingredients.all():
                self.assertFalse(food.is_banned(ingredient.product, banned), (recipe.name, ingredient.product.name))

    def test_banned_products_never_appear_in_the_plan(self):
        cases = [['meat'], ['fish'], ['dairy'], ['gluten'], ['nuts'], ['meat', 'fish'], [self.ids['яйце'], 'dairy'],
                 [group.code for group in food.GROUPS]]
        for banned in cases:
            for calories in ('1200', '2000', '3000'):
                for variant in ('0', '3'):
                    with self.subTest(banned=banned, calories=calories, variant=variant):
                        days = views.build_plan_days(views.read_choices({
                            'period': 'week', 'calories': calories, 'variant': variant, 'ban': food.join_tokens(banned),
                        }))
                        products = {item['product'] for day in days for meal in day['day'] for item in meal['meal']}
                        self.assertEqual([p.name for p in products if food.is_banned(p, banned)], [])

    def test_swap_in_the_address_cannot_bring_a_banned_dish_back(self):
        chicken = Recipe.objects.get(name='Гречка з куркою')
        caesar = Recipe.objects.get(name='Цезар з куркою')
        response = self.client.get('/', {'ban': 'meat', 'swaps': f'0.1.{chicken.pk},0.1.{caesar.pk}.1'})
        self.assertNoBanned(self.names_in(response), ['meat'])

    def test_swap_menus_offer_only_allowed_dishes(self):
        response = self.client.get('/', {'ban': 'meat.dairy'})
        offered = [option['name'] for meal in response.context['view']['meals'] for menu in meal['swaps'] for option in menu['options']]
        self.assertGreater(len(offered), 20)
        self.assertNoBanned(offered, ['meat', 'dairy'])

    def test_liked_products_come_more_often_and_macros_stay_close(self):
        salmon = self.ids['лосось']

        def build(like):
            """Чотири тижневі раціони → (скільки прийомів із лососем, найбільший промах БЖВ за тиждень у в. п.)."""
            meals, miss = 0, 0
            for variant in range(4):
                days = views.build_plan_days(views.read_choices({'period': 'week', 'variant': str(variant), 'like': like}))
                meals += sum(any(str(item['product'].pk) == salmon for item in meal['meal']) for day in days for meal in day['day'])
                miss = max(miss, *(abs(got - want) for got, want in zip(macro_percents(period_totals(days)), (30, 30, 40))))
            return meals, miss

        usual, _ = build('')
        liked, miss = build(salmon)
        self.assertGreaterEqual(liked, usual * 2)
        self.assertLess(miss, 3)

    def test_ban_wins_over_like(self):
        salmon = self.ids['лосось']
        response = self.save(ban=[salmon], like=[salmon, self.ids['хек']])
        self.assertIn(f'ban={salmon}&like={self.ids["хек"]}', response.url)

    def test_guest_choice_lives_in_the_address_and_comes_back_from_the_session(self):
        response = self.save(ban=['dairy', self.ids['хек']], query='calories=2500&swaps=0.1.5&period=week')
        self.assertEqual(response.url, f"/?period=week&calories=2500&ban=dairy.{self.ids['хек']}")      # старі заміни скинуто
        # сторінки, що не передають параметри далі (калькулятор, приватність), заборону не гублять
        for url in ('/', '/shopping/', '/?calories=1800'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn(f"ban=dairy.{self.ids['хек']}", response.url)
        self.assertIn('calories=1800', response.url)
        html = self.client.get('/', {'ban': 'dairy'}).content.decode()
        self.assertIn('<input type="hidden" name="ban" value="dairy">', html)                          # форма «Ціль» теж несе її далі
        self.save()                                                                                    # усе дозволили знову
        self.assertEqual(self.client.get('/').status_code, 200)

    def test_account_keeps_choice_in_the_profile_only(self):
        user = make_account()
        self.client.force_login(user)
        response = self.save(ban=['fish'], like=[self.ids['гречка']], query='calories=2000&ban=dairy')
        self.assertEqual(response.url, '/?calories=2000')
        profile = Profile.objects.get(user=user)
        self.assertEqual((profile.banned, profile.liked), (['fish'], [self.ids['гречка']]))
        # чуже чи старе посилання заборону не обходить
        for params in ({'calories': '2000'}, {'calories': '2000', 'ban': 'dairy'}, {'calories': '2000', 'ban': ''}):
            response = self.client.get('/', params)
            self.assertEqual(response.context['banned_names'], ['риба й морепродукти'])
            self.assertNoBanned(self.names_in(response), ['fish'])

    def test_account_page_has_a_preferences_card_and_saves_back_to_it(self):
        user = make_account()
        self.client.force_login(user)
        html = self.client.get(reverse('account')).content.decode()
        self.assertIn('id="food-title">Вподобання</h2>', html)
        self.assertIn('Вибрати продукти', html)
        response = self.client.post(reverse('food_save'), {'ban': ['nuts'], 'like': [self.ids['рис']], 'back': 'account'}, follow=True)
        self.assertRedirects(response, reverse('account'))
        self.assertContains(response, '<span>Не їм:</span> горіхи')
        self.assertContains(response, '<span>Люблю:</span> рис')
        self.assertContains(response, 'name="ban" value="nuts" data-food-group checked')
        # гостя профіль не чекає: його повертаємо до раціону
        self.client.logout()
        self.assertTrue(self.client.post(reverse('food_save'), {'ban': ['nuts'], 'back': 'account'}).url.startswith('/?'))

    def test_profile_ban_reaches_goal_shopping_and_saved_plan(self):
        user = make_account()
        Profile.objects.create(user=user, banned=['meat', 'fish'])
        self.client.force_login(user)
        rows = self.client.get('/shopping/', {'period': 'week'}).context['rows']
        self.assertEqual([row['product'].name for row in rows if food.is_banned(row['product'], ['meat', 'fish'])], [])
        self.client.post(reverse('plan_save'), {'query': 'period=week', 'name': 'Без м’яса'})
        items = MealPlan.objects.get(owner=user).items.select_related('product')
        self.assertEqual([item.product.name for item in items if food.is_banned(item.product, ['meat', 'fish'])], [])
        self.client.post(reverse('goal_save'), {'calories': '2200', 'protein_pct': '30', 'fat_pct': '30', 'carbs_pct': '40'})
        profile = Profile.objects.get(user=user)
        self.assertEqual((profile.calories, profile.banned), (2200, ['meat', 'fish']))                 # ціль не стерла заборон

    def test_silpo_gets_no_banned_products(self):
        user = make_account()
        Profile.objects.create(user=user, banned=['meat'])
        self.client.force_login(user)
        for method, url, name in (('get', reverse('silpo_prices'), 'find_prices'), ('post', reverse('silpo_cart'), 'build_cart')):
            with patch('nutrition.views.silpo.is_connected', return_value=True), patch('nutrition.views.silpo.McpConnection'), \
                    patch(f'nutrition.views.silpo.{name}', side_effect=silpo.SilpoError('стоп')) as call:
                getattr(self.client, method)(url, {'period': 'week', 'query': 'period=week'})
            products = call.call_args.args[1]
            self.assertTrue(products)
            self.assertEqual([product.name for product in products if product.is_meat], [])

    def test_login_adds_guest_choice_to_the_profile(self):
        user = make_account()
        Profile.objects.create(user=user, calories=1700, banned=['fish'], liked=[self.ids['хліб']])
        self.save(ban=['nuts', self.ids['хліб']], like=[self.ids['рис']])
        request = RequestFactory().get('/')
        request.user, request.session = user, self.client.session
        food.move_session_food(request)
        profile = Profile.objects.get(user=user)
        self.assertEqual(profile.banned, ['fish', 'nuts', self.ids['хліб']])
        self.assertEqual((profile.liked, profile.calories), ([self.ids['рис']], 1700))
        self.assertNotIn(food.SESSION_KEY, request.session)

    def test_registration_keeps_guest_choice(self):
        self.save(ban=['gluten'])
        self.client.post(reverse('register'), {
            'email': 'new@example.com', 'password1': 'dovhyi-Parol-77', 'password2': 'dovhyi-Parol-77',
        })
        self.assertEqual(Profile.objects.get().banned, ['gluten'])

    def test_too_many_bans_explain_which_meal_is_empty(self):
        eggs_and_grains = [self.ids[name] for name in ('яйце', 'рис', 'пшоно', 'картопля', 'банан', 'яблуко', 'гречка', 'кукурудзяна крупа')]
        response = self.save(ban=['dairy', 'gluten', *eggs_and_grains], follow=True)
        self.assertTrue(response.context['food_error'])
        self.assertContains(response, 'Без заборонених продуктів не лишилось страв на прийом: сніданок.')
        self.assertContains(response, 'id="food" open')
        self.assertNotContains(response, 'id="goal" open')

    def test_few_dishes_give_a_warning(self):
        self.assertNotContains(self.client.get('/', {'ban': 'fish'}), 'повторюватимуться')
        response = self.client.get('/', {'ban': food.join_tokens(['dairy', 'gluten', self.ids['яйце']])})
        self.assertContains(response, 'Сніданок: через заборонені продукти лишилось страв')

    def test_garbage_in_the_address_or_form_is_ignored(self):
        self.assertEqual(food.split_tokens('dairy.12.12.007.<b>.-1.²..meat.' + '9' * 20), ['meat', 'dairy', '7', '12'])
        self.assertEqual(self.client.get('/', {'ban': '<script>.99999999', 'like': 'dairy.x'}).status_code, 200)
        self.assertEqual(self.save(ban=['99999999', 'x'], like=['dairy']).url, '/?')

    def test_panel_shows_the_choice(self):
        response = self.client.get('/', {'ban': f"dairy.{self.ids['хек']}", 'like': self.ids['гречка']})
        self.assertContains(response, 'Не їм: молочне, хек')
        self.assertContains(response, 'Люблю: гречка')
        rows = response.context['food_products']
        self.assertEqual({row['name'] for row in rows[:2]}, {'хек', 'гречка'})                         # вибране — зверху списку
        self.assertContains(self.client.get('/'), 'їм усе')

    def test_saved_plan_is_not_touched_by_later_bans(self):
        user = make_account()
        self.client.force_login(user)
        self.client.post(reverse('plan_save'), {'query': 'period=week', 'name': 'Старий'})
        plan = MealPlan.objects.get(owner=user)
        url = reverse('plan_detail', args=[plan.pk])
        before, count = self.names_in(self.client.get(url)), plan.items.count()
        self.save(ban=['meat', 'fish', 'dairy'])
        response = self.client.get(url)
        self.assertEqual((self.names_in(response), plan.items.count()), (before, count))
        self.assertNotContains(response, 'заборонен')


class SaladTests(RecipeDataMixin, TestCase):
    """Салат — невелика порція до основної страви: підбір, заміни в адресі, сторінка й збереження."""

    def setUp(self):
        """Шість страв і два салати зі своїх продуктів (100 ккал на 100 г)."""
        self.make_recipes()
        greens = Product.objects.create(name='зелень', calories=100, proteins=10, fats=4, carbs=6)
        beet = Product.objects.create(name='буряк', calories=100, proteins=5, fats=4, carbs=11)
        self.green = self.make_salad('Зелений салат', greens)
        self.beet = self.make_salad('Буряковий салат', beet)
        self.main = Recipe.objects.get(name='Страва А')

    def make_salad(self, name, product):
        """Салат з одного продукту, 300 г на порцію; лише на обід і вечерю."""
        recipe = Recipe.objects.create(name=name, is_salad=True, for_breakfast=False, steps='Наріж.')
        RecipeIngredient.objects.create(recipe=recipe, product=product, grams=300)
        return recipe

    def lunch(self, swaps=''):
        """Обід дня на 2000 ккал (800 ккал) із замінами → прийом."""
        return views.build_plan_days(views.read_choices({'period': 'day', 'swaps': swaps}))[0]['day'][1]

    def names(self, meal):
        """Назви страв прийому."""
        return [dish['recipe_name'] for dish in meal['dishes']]

    def test_portions_salad_is_small_and_main_gives_the_rest(self):
        for calories, grams in ((480, 150), (800, 200), (1600, 250)):
            meal = planner.build_meal('Обід', calories, (self.main, self.green))
            self.assertAlmostEqual(sum(item['grams'] for item in meal['dishes'][1]['meal']), grams)
            self.assertAlmostEqual(meal_totals(meal['meal'])['calories'], calories)

    def test_very_rich_salad_leaves_half_of_the_meal_to_the_main_dish(self):
        rich = self.make_salad('Самий горіх', Product.objects.create(name='горіх', calories=700, proteins=20, fats=60, carbs=20))
        meal = planner.build_meal('Обід', 800, (self.main, rich))
        self.assertAlmostEqual(meal_totals(meal['dishes'][0]['meal'])['calories'], 400)

    def test_pair_never_shares_a_noticeable_product(self):
        chicken_salad = self.make_salad('Салат із білком', self.products['protein'])
        pairs = planner.salad_pairs([self.main], [self.green, chicken_salad])
        self.assertEqual(pairs, [(self.main, self.green)])
        RecipeIngredient.objects.create(recipe=self.green, product=self.products['fat'], grams=5)     # ложка олії — не повтор
        self.assertEqual(planner.salad_pairs([self.main], [self.green]), [(self.main, self.green)])

    def test_only_salads_in_the_database_still_give_a_plan(self):
        Recipe.objects.filter(is_salad=False).exclude(name='Сніданкова').delete()
        self.assertEqual(len(self.build(days_count=1)[0]['day']), 3)

    def test_swaps_change_main_and_salad_separately(self):
        both = f'0.1.{self.main.pk},0.1.{self.green.pk}.1'
        self.assertEqual(self.names(self.lunch(both)), ['Страва А', 'Зелений салат'])
        self.assertAlmostEqual(meal_totals(self.lunch(both)['meal'])['calories'], 800)
        self.assertEqual(self.names(self.lunch(f'0.1.{self.main.pk},0.1.0.1')), ['Страва А'])          # без салату
        main_as_salad = f'0.1.{self.main.pk},0.1.0.1,0.1.{self.main.pk}.1'
        self.assertEqual(self.names(self.lunch(main_as_salad))[0], 'Страва А')                         # основна салатом не стане

    def test_old_link_with_a_salad_as_the_whole_meal_now_adds_it_to_a_main_dish(self):
        names = self.names(self.lunch(f'0.1.{self.green.pk}'))
        self.assertEqual(len(names), 2)
        self.assertEqual(names[1], 'Зелений салат')

    def test_salad_does_not_fit_breakfast(self):
        days = views.build_plan_days(views.read_choices({'period': 'day', 'swaps': f'0.0.{self.green.pk}.1'}))
        self.assertEqual(len(days[0]['day'][0]['dishes']), 1)

    def test_swap_part_in_the_address(self):
        raw = '0.1.12,0.1.56.1,2.1.0.1'
        self.assertEqual(views.parse_swaps(raw), {(0, 1): 12, (0, 1, 1): 56, (2, 1, 1): 0})
        self.assertEqual(views.format_swaps(views.parse_swaps(raw)), raw)
        self.assertEqual(views.parse_swaps('0.1.12.2,0.1.12.1.1'), {})

    def test_page_shows_both_dishes_and_buttons(self):
        params = {'period': 'day', 'meal': '1', 'swaps': f'0.1.{self.main.pk},0.1.{self.green.pk}.1'}
        html = self.client.get('/', params).content.decode()
        self.assertIn('Страва А<span class="meal-salad">+ Зелений салат</span>', html)
        self.assertIn('<span>Рецепт: Зелений салат</span>', html)
        for text in ('Замінити страву', 'Замінити салат', 'Прибрати салат', 'Повернути, як підібрав застосунок'):
            self.assertIn(text, html)
        params['swaps'] = f'0.1.{self.main.pk},0.1.0.1'
        response = self.client.get('/', params)
        chosen = response.context['view']['chosen']
        self.assertEqual([menu['title'] for menu in chosen['swaps']], ['Замінити страву', 'Додати салат'])
        mains, salads = ({option['name'] for option in menu['options']} for menu in chosen['swaps'])
        self.assertFalse(mains & {'Зелений салат', 'Буряковий салат'})
        self.assertLessEqual(salads, {'Зелений салат', 'Буряковий салат'})
        self.assertNotIn('Замінити салат', [menu['title'] for menu in response.context['view']['meals'][0]['swaps']])

    def test_saved_plan_keeps_both_dishes(self):
        user = make_account()
        self.client.force_login(user)
        swaps = f'0.1.{self.main.pk},0.1.{self.green.pk}.1'
        self.client.post(reverse('plan_save'), {'query': f'period=day&swaps={swaps}', 'name': 'Із салатом'})
        plan = MealPlan.objects.get(name='Із салатом')
        from nutrition.plans import load_plan_days
        loaded, built = load_plan_days(plan)[0]['day'][1], self.lunch(swaps)
        self.assertEqual(self.names(loaded), ['Страва А', 'Зелений салат'])
        self.assertAlmostEqual(loaded['calories'], 800)
        self.assertEqual([item['grams'] for item in loaded['meal']], [item['grams'] for item in built['meal']])
        html = self.client.get(reverse('plan_detail', args=[plan.pk]), {'meal': '1'}).content.decode()
        self.assertIn('+ Зелений салат', html)


class SnackTests(RecipeDataMixin, TestCase):
    """Перекуси: від 2200 ккал з'являються в дні, і на них стають лише страви для перекусу."""

    def setUp(self):
        """Шість звичайних страв і чотири перекуси."""
        self.make_recipes()
        for index, grams in enumerate([(30, 15, 40), (20, 20, 30), (40, 10, 30), (25, 25, 35)]):
            self.make_recipe(f'Горішки {index}', *grams, for_breakfast=False, for_lunch=False, for_dinner=False, for_snack=True)

    def build(self, calories, days_count=7):
        """Раціон на days_count днів із ціллю 30/30/40."""
        return build_recipe_period(Recipe.objects.prefetch_related('ingredients__product'), days_count, calories, 0.3, 0.3, 0.4)

    def test_schedule_depends_on_calories(self):
        names = {calories: list(planner.day_schedule(calories)) for calories in (1200, 2199, 2200, 2799, 2800, 5000)}
        three, four = ['Сніданок', 'Обід', 'Вечеря'], ['Сніданок', 'Обід', 'Перекус', 'Вечеря']
        five = ['Сніданок', 'Ранковий перекус', 'Обід', 'Денний перекус', 'Вечеря']
        self.assertEqual(names, {1200: three, 2199: three, 2200: four, 2799: four, 2800: five, 5000: five})
        for _, schedule in planner.MEAL_SCHEDULES:
            self.assertAlmostEqual(sum(schedule.values()), 1)
            self.assertLessEqual(set(schedule), set(MEAL_FLAGS))       # кожен прийом знає, які страви на нього годяться

    def test_snack_slots_get_only_snacks_and_every_meal_keeps_its_calories(self):
        for calories, meals_count in ((2000, 3), (2500, 4), (3000, 5)):
            with self.subTest(calories=calories):
                for day in self.build(calories):
                    self.assertEqual(len(day['day']), meals_count)
                    self.assertEqual(len(set(menu(day))), meals_count)            # за день нічого не повторюється
                    for meal in day['day']:
                        recipe = Recipe.objects.get(name=meal['recipe_name'])
                        self.assertTrue(recipe.fits_meal(meal['name']), (meal['name'], recipe.name))
                        self.assertAlmostEqual(meal_totals(meal['meal'])['calories'], meal['calories'])
                    self.assertAlmostEqual(day_totals(day['day'])['calories'], calories)

    def test_without_snack_dishes_day_keeps_three_meals(self):
        Recipe.objects.filter(for_snack=True).delete()
        for day in self.build(3000, days_count=2):
            self.assertEqual([meal['name'] for meal in day['day']], ['Сніданок', 'Обід', 'Вечеря'])

    def test_swap_on_snack_takes_only_snacks(self):
        from nutrition.views import build_plan_days, read_choices
        days = build_plan_days(read_choices({'period': 'day', 'calories': '2500'}))
        self.assertEqual(days[0]['day'][2]['name'], 'Перекус')
        self.assertFalse(planner.swap_meal(days, 0, 2, Recipe.objects.get(name='Страва А')))
        snack = next(name for name in ('Горішки 0', 'Горішки 1') if name != days[0]['day'][2]['recipe_name'])
        self.assertTrue(planner.swap_meal(days, 0, 2, Recipe.objects.get(name=snack)))
        self.assertEqual(days[0]['day'][2]['recipe_name'], snack)

    def test_page_explains_snacks_only_when_they_are_there(self):
        note = 'додаємо перекуси'
        self.assertNotIn(note, self.client.get('/', {'period': 'day', 'calories': '2000'}).content.decode())
        html = self.client.get('/', {'period': 'day', 'calories': '2500', 'meal': '2'}).content.decode()
        self.assertIn(note, html)
        self.assertIn('Перекус · 375 ккал', html)

    def test_snack_card_has_its_own_smaller_style(self):
        # 2500 ккал: один перекус — його картка позначена і на комп'ютері, і на телефоні
        html = self.client.get('/', {'period': 'day', 'calories': '2500'}).content.decode()
        self.assertEqual(html.count('meal-card meal-snack'), 1)
        self.assertEqual(html.count('meal-fold meal-snack'), 1)
        html = self.client.get('/', {'period': 'day', 'calories': '2000'}).content.decode()
        self.assertNotIn('meal-snack', html)

    def test_swap_menu_on_snack_lists_only_snacks(self):
        from nutrition.views import read_choices, swap_options
        choices = read_choices({'period': 'day', 'calories': '2500'})
        request = RequestFactory().get('/', {'period': 'day', 'calories': '2500'})
        recipes = list(Recipe.objects.prefetch_related('ingredients__product'))
        offered = [option['name'] for option in swap_options(recipes, choices, request, (0, 2), 'Перекус', set())]
        self.assertEqual(sorted(offered), [f'Горішки {index}' for index in range(4)])

    def test_saved_plan_keeps_snacks(self):
        from nutrition.plans import load_plan_days, save_plan
        from nutrition.views import read_choices
        choices = read_choices({'period': 'day', 'calories': '3000'})
        days = self.build(3000, days_count=1)
        plan = save_plan('З перекусами', choices, days)
        loaded = load_plan_days(plan)
        self.assertEqual([meal['name'] for meal in loaded[0]['day']], list(planner.day_schedule(3000)))
        self.assertEqual(menu(loaded[0]), menu(days[0]))


class BackupTests(SimpleTestCase):
    def make_db(self, folder):
        path = os.path.join(folder, 'db.sqlite3')
        connection = sqlite3.connect(path)
        with connection:
            connection.execute('CREATE TABLE plan (name TEXT)')
            connection.execute("INSERT INTO plan VALUES ('Мій раціон')")
        connection.close()
        return path

    def test_copy_has_the_same_data(self):
        with tempfile.TemporaryDirectory() as folder:
            target = backup_database(self.make_db(folder), now=datetime(2026, 11, 18, 14, 5))
            self.assertEqual(target.name, 'db-2026-11-18_14-05-00.sqlite3')
            self.assertEqual(target.parent.name, 'backups')
            connection = sqlite3.connect(target)
            self.assertEqual(connection.execute('SELECT name FROM plan').fetchall(), [('Мій раціон',)])
            connection.close()

    def test_only_newest_copies_are_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.make_db(folder)
            for day in (15, 16, 17, 18):
                target = backup_database(path, keep=2, now=datetime(2026, 11, day))
            names = sorted(item.name for item in target.parent.iterdir())
            self.assertEqual(names, ['db-2026-11-17_00-00-00.sqlite3', 'db-2026-11-18_00-00-00.sqlite3'])

    def test_no_database_yet_means_no_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(backup_database(os.path.join(folder, 'db.sqlite3')))
            self.assertEqual(os.listdir(folder), [])


class RecipeAdminQueryTests(RecipeDataMixin, TestCase):
    """Список страв в адмінці: колонка «На порцію» не робить окремих запитів на кожну страву (проблема N+1)."""

    def setUp(self):
        self.make_recipes()
        self.client.force_login(get_user_model().objects.create_superuser('admin-test', password=None))

    def count_queries(self):
        """Скільки запитів до бази робить відкриття списку страв."""
        with CaptureQueriesContext(database) as queries:
            self.assertEqual(self.client.get('/admin/nutrition/recipe/').status_code, 200)
        return len(queries)

    def test_query_count_does_not_grow_with_recipes(self):
        few = self.count_queries()
        for number in range(10):
            self.make_recipe(f'Ще страва {number}', 30, 15, 40)
        self.assertEqual(self.count_queries(), few)
