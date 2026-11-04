"""seq запросов MAX не должен выходить за int16 (иначе сервер рвёт соединение)."""
from maxbridge.maxproto.ws import SEQ_LIMIT, MaxWSClient


def test_seq_cycles_below_int16():
    period = SEQ_LIMIT - 1
    seq = MaxWSClient._new_seq()
    values = [next(seq) for _ in range(period * 3)]
    assert min(values) == 1
    assert max(values) == period < 32767
    assert values[0] == 1 and values[period - 1] == period
    assert values[period] == 1  # после круга снова с единицы
