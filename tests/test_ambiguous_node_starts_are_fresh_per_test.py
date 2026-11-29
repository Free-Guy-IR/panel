import time

from app.fork.operation import node_extras

NODE_ID = 5


def test_one_test_leaves_an_ambiguous_start_for_a_node():
    node_extras._ambiguous_starts[NODE_ID] = time.monotonic() + 600
    assert node_extras.ambiguous_start_pending(NODE_ID)


def test_the_next_test_sees_no_ambiguous_start_left_for_that_node():
    assert not node_extras.ambiguous_start_pending(NODE_ID)
    assert node_extras._ambiguous_starts == {}
