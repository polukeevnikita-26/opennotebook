import pytest

from open_notebook.services.arithmetic import verified_results


@pytest.mark.parametrize(("sentence", "evidence", "expected"), [
    ("Путь займёт 5 часов: 10 км / 2 км в час.", "Длина 10 км, скорость 2 км в час.", {"5"}),
    ("Получится 3,5: 1,5 + 2.", "Первое значение 1,5, второе 2.", {"3.5"}),
    ("Итого 12: 3 × 4.", "Числа: 3 и 4.", {"12"}),
    ("Осталось 2: 5 − 3.", "Числа: 5 и 3.", {"2"}),
    ("Результат 0: 0 / 2.", "Числа: 0 и 2.", {"0"}),
    ("Результат 5: 10 / 2.", "Указано только 10.", set()),
    ("Результат 5: 10 / 0.", "Указаны 10 и 0.", set()),
    ("Результат 5%: 10% / 2.", "Указаны 10% и 2.", set()),
    ("Результат 6: 10 / 2 + 1.", "Указаны 10, 2 и 1.", set()),
    ("Результат 5: -10 / 2.", "Указаны 10 и 2.", set()),
    ("Результат 5.", "Указаны 10 и 2.", set()),
])
def test_verified_simple_arithmetic(sentence, evidence, expected):
    assert verified_results(sentence, evidence) == expected


def test_decimal_division_does_not_approve_rounded_result():
    assert "0.33" not in verified_results("Результат 0,33: 1 / 3.", "Числа 1 и 3.")
