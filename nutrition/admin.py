from django.contrib import admin
from .models import MealPlan, Product, Recipe, RecipeIngredient
from .planner import recipe_totals

class ProductAdmin(admin.ModelAdmin):
    list_display = ['name', 'calories', 'proteins', 'fats', 'carbs', 'fdc_id', 'silpo_search']
    # бічний фільтр: штучні / вагові та групи («Без молочного»)
    list_filter = ['unit', 'is_meat', 'is_fish', 'is_dairy', 'has_gluten', 'is_nut']
    search_fields = ['name']        # поле пошуку за назвою вгорі

admin.site.register(Product, ProductAdmin)


class MealPlanAdmin(admin.ModelAdmin):
    list_display = ['name', 'created_at', 'days_count', 'calories']
    search_fields = ['name']

admin.site.register(MealPlan, MealPlanAdmin)


class RecipeIngredientInline(admin.TabularInline):
    model = RecipeIngredient
    extra = 3                       # скільки порожніх рядків показати для нових продуктів


class RecipeAdmin(admin.ModelAdmin):
    list_display = ['name', 'for_breakfast', 'for_lunch', 'for_dinner', 'for_snack', 'is_salad', 'portion_summary']
    list_filter = ['for_breakfast', 'for_lunch', 'for_dinner', 'for_snack', 'is_salad']
    search_fields = ['name']
    inlines = [RecipeIngredientInline]   # продукти редагуємо прямо на сторінці страви

    def get_queryset(self, request):
        """Страви разом з інгредієнтами й продуктами: інакше колонка «На порцію» робила б кілька запитів на кожну страву."""
        return super().get_queryset(request).prefetch_related('ingredients__product')

    @admin.display(description='На порцію')
    def portion_summary(self, recipe):
        """Калорії, БЖВ і вартість однієї порції — колонка в списку страв."""
        totals = recipe_totals(recipe)
        summary = (
            f"{totals['calories']:.0f} ккал · Б {totals['protein']:.1f} г · "
            f"Ж {totals['fat']:.1f} г · В {totals['carbs']:.1f} г"
        )
        if totals['cost'] is not None:
            summary += f" · {totals['cost']:.2f} грн"
        return summary

admin.site.register(Recipe, RecipeAdmin)
