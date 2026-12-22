"""Readings wait in order, once each, within their limit."""

from custom_components.energy_broker.buffer import BATCH, Buffer


def fill(buffer: Buffer, count: int) -> None:
    for index in range(count):
        buffer.add(1, float(index), 0.0)


def drain(buffer: Buffer) -> list[float]:
    out: list[float] = []
    while (batch := buffer.oldest()) is not None:
        out += batch.at
        buffer.written(batch)
    return out


def test_everything_comes_out_once_and_in_order() -> None:
    buffer = Buffer(10 * BATCH)
    fill(buffer, 2 * BATCH + 7)
    assert drain(buffer) == [float(index) for index in range(2 * BATCH + 7)]
    assert len(buffer) == 0


def test_a_batch_being_written_takes_no_more() -> None:
    buffer = Buffer(10 * BATCH)
    fill(buffer, 3)
    batch = buffer.oldest()
    assert batch is not None
    buffer.add(1, 99.0, 0.0)
    assert len(batch.at) == 3
    assert buffer.oldest() is batch
    buffer.written(batch)
    assert drain(buffer) == [99.0]


def test_the_oldest_make_room_even_while_being_written() -> None:
    buffer = Buffer(2 * BATCH)
    fill(buffer, 2 * BATCH)
    batch = buffer.oldest()
    assert batch is not None
    buffer.add(1, -1.0, 0.0)
    assert (buffer.lost, len(buffer)) == (BATCH, BATCH + 1)
    buffer.written(batch)
    assert len(buffer) == BATCH + 1
