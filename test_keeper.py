#!/usr/bin/env python3
"""Offline tests for keeper.py — no Kraken required.

The interesting thing to prove is the double-buffer invariant: a frame is
never written into the bucket the panel is currently displaying.  A fake HID
plus bulk endpoint records the command stream, and the tests assert against it.

Run with:  python3 -m unittest test_keeper -v
"""

import unittest

from PIL import Image

import keeper as k


# liquid 30.5 °C, pump 1808 rpm, fan 800 rpm
STATUS_PAYLOAD = {
    15: 30, 16: 5, 17: 0x10, 18: 0x07, 19: 100,
    23: 0x20, 24: 0x03, 25: 55,
}


class FakeHID:
    """Records 64-byte reports and answers them like the firmware would.

    Two behaviours here are load-bearing, because they are what a naive
    take-the-next-report implementation gets wrong:

    * ``chatty`` injects an unsolicited ``75 01`` status report ahead of each
      reply.  The real device does this roughly twice a second — initialize()
      asks it to (``70 02 .. B8``), which is why liquidctl can read a status
      report without writing anything first.
    * every command is acknowledged, including the transfer-end that
      ``keeper`` deliberately does not read, so its reply is left in the queue
      to be mistaken for the next command's.
    """

    def __init__(self, chatty=True):
        self.sent = []          # every report written, as a list of ints
        self.queue = []         # replies waiting to be read
        self.drained = 0        # how many times the queue was cleared
        self.stale_dropped = 0  # replies discarded by a drain
        self.orientation = 0
        self.chatty = chatty
        self.fail_switch_to = None  # bucket index whose flip should fail

    # -- the parts keeper.Kraken calls --

    def write(self, data):
        assert len(data) == k.HID_REPORT_LEN, f"short report: {len(data)}"
        self.sent.append(list(data))
        if self.chatty:
            # A solicited and an unsolicited status report are the same
            # report, so this carries the same payload — prefix filtering
            # cannot tell them apart, and does not need to.
            self._push((0x75, 0x01), extra=STATUS_PAYLOAD)
        self._respond(data)

    def read(self, _length, timeout=None):
        if not self.queue:
            raise AssertionError("read with no reply queued")
        return self.queue.pop(0)

    def clear_enqueued_reports(self):
        self.drained += 1
        self.stale_dropped += len(self.queue)
        self.queue.clear()

    # -- firmware behaviour --

    def _push(self, prefix, ok=True, extra=None):
        msg = [0x00] * k.HID_REPORT_LEN
        msg[0], msg[1] = prefix
        msg[k.REPLY_OK_BYTE] = 0x01 if ok else 0x00
        for off, val in (extra or {}).items():
            msg[off] = val
        self.queue.append(msg)

    def _respond(self, data):
        """Acknowledge with the request prefix's first byte incremented."""
        op = (data[0], data[1])
        echo = (data[0] + 1, data[1])
        if op == tuple(k.CMD_LCD_INFO):
            self._push(echo, extra={0x18: 80, 0x1A: self.orientation})
        elif op == tuple(k.CMD_BUCKET_SWITCH):
            self._push(echo, ok=(data[3] != self.fail_switch_to))
        elif op == tuple(k.CMD_STATUS):
            self._push(echo, extra=STATUS_PAYLOAD)
        else:
            # Everything else — bucket setup/delete, transfer start, transfer
            # prep, transfer *end*, and the speed profile — is acknowledged
            # whether or not keeper bothers to read it.
            self._push(echo)


class FakeBulk:
    """Records writes to the asset endpoint."""

    def __init__(self):
        self.writes = []

    def write(self, endpoint, data):
        assert endpoint == k.BULK_ENDPOINT
        self.writes.append(bytes(data))

    @property
    def total_bytes(self):
        return sum(len(w) for w in self.writes)


def make_kraken(orientation=0, chatty=True):
    """A Kraken wired to fakes.

    Runs the real __init__ and only swaps the two transports, so the fixture
    cannot drift out of sync with the object's actual state.
    """
    kr = k.Kraken()
    kr.hid = FakeHID(chatty=chatty)
    kr.hid.orientation = orientation
    kr.bulk = FakeBulk()
    return kr


def switches(hid):
    """Every bucket the display was switched to, in order."""
    return [(d[2], d[3]) for d in hid.sent
            if (d[0], d[1]) == tuple(k.CMD_BUCKET_SWITCH)]


def transfers(hid):
    """Every bucket a transfer was started into, in order."""
    return [d[2] for d in hid.sent
            if (d[0], d[1]) == tuple(k.CMD_XFER_START)]


class TestGeometry(unittest.TestCase):
    def test_buckets_do_not_overlap(self):
        # Bucket 1 begins exactly where bucket 0 ends.
        self.assertEqual(k.FRAME_BLOCKS * 1024,
                         ((k.BULK_HEADER_LEN + k.FRAME_BYTES) + 1023) // 1024 * 1024)
        self.assertGreaterEqual(k.FRAME_BLOCKS * 1024,
                                k.BULK_HEADER_LEN + k.FRAME_BYTES)

    def test_both_frames_fit_in_asset_memory(self):
        self.assertLessEqual(k.FRAME_BLOCKS * 2, k.LCD_TOTAL_BLOCKS)

    def test_reports_fit_in_one_hid_write(self):
        cid, _, _ = k.SPEED_CHANNELS["fan"]
        msg = k.CMD_SPEED_PROFILE + cid + [100] * len(k.PROFILE_TEMPS)
        self.assertLessEqual(len(msg), k.HID_REPORT_LEN)


class TestFrameEncoding(unittest.TestCase):
    def test_matches_liquidctl_byte_for_byte(self):
        """The wire format must match the driver we derived it from."""
        src = k.draw_gauge(47.0)
        for rot in range(4):
            with self.subTest(orientation=rot * 90):
                data = src.resize((k.LCD_SIZE, k.LCD_SIZE)) \
                          .rotate(rot * -90).convert("RGB")
                expect = bytearray()
                for px in data.getdata():
                    expect += bytes((px[0], px[1], px[2], 0))

                kr = make_kraken()
                kr.orientation = rot
                self.assertEqual(kr.encode_frame(src), bytes(expect))

    def test_frame_is_exactly_one_screen(self):
        kr = make_kraken()
        self.assertEqual(len(kr.encode_frame(k.draw_gauge(40.0))), k.FRAME_BYTES)

    def test_padding_byte_is_zero_not_alpha(self):
        kr = make_kraken()
        # A fully opaque image must still pack a 0x00 fourth byte.
        opaque = Image.new("RGBA", (k.LCD_SIZE, k.LCD_SIZE), (10, 20, 30, 255))
        self.assertEqual(kr.encode_frame(opaque)[:8],
                         bytes((10, 20, 30, 0, 10, 20, 30, 0)))


class TestInit(unittest.TestCase):
    def test_allocates_two_buckets_and_reads_orientation(self):
        kr = make_kraken(orientation=2)
        kr._init_lcd()

        self.assertTrue(kr.lcd_ready)
        self.assertEqual(kr.orientation, 2)

        setups = [d for d in kr.hid.sent
                  if (d[0], d[1]) == tuple(k.CMD_BUCKET_SETUP)]
        self.assertEqual(len(setups), 2)

        # bucket 0 at block 0, bucket 1 immediately after it
        self.assertEqual((setups[0][2], setups[0][3]), (0, 1))
        self.assertEqual(int.from_bytes(bytes(setups[0][4:6]), "little"), 0)
        self.assertEqual((setups[1][2], setups[1][3]), (1, 2))
        self.assertEqual(int.from_bytes(bytes(setups[1][4:6]), "little"),
                         k.FRAME_BLOCKS)
        for s in setups:
            self.assertEqual(int.from_bytes(bytes(s[6:8]), "little"),
                             k.FRAME_BLOCKS)

    def test_releases_panel_before_clearing_buckets(self):
        """The firmware will not delete the bucket it is reading from."""
        kr = make_kraken()
        kr._init_lcd()

        order = [i for i, d in enumerate(kr.hid.sent)
                 if (d[0], d[1]) in (tuple(k.CMD_BUCKET_SWITCH),
                                     tuple(k.CMD_BUCKET_DELETE))]
        first = kr.hid.sent[order[0]]
        self.assertEqual((first[0], first[1]), tuple(k.CMD_BUCKET_SWITCH))
        self.assertEqual(first[2], k.MODE_LIQUID)

    def test_sweeps_every_bucket_and_the_deletes_land(self):
        """_delete_bucket swallows exceptions, so assert it really succeeded."""
        kr = make_kraken()
        kr._init_lcd()

        deleted = [d[2] for d in kr.hid.sent
                   if (d[0], d[1]) == tuple(k.CMD_BUCKET_DELETE)]
        self.assertEqual(sorted(set(deleted)), list(range(16)))
        # Re-run one directly: a False here means the reply never parsed,
        # which the caller cannot see.
        self.assertTrue(kr._delete_bucket(0))

    def test_first_frame_lands_in_bucket_zero(self):
        kr = make_kraken()
        kr._init_lcd()
        kr.show(k.draw_gauge(40.0))
        self.assertEqual(transfers(kr.hid), [0])
        self.assertEqual(kr._front, 0)


class TestDoubleBuffer(unittest.TestCase):
    """The invariant the whole design exists to hold."""

    def test_never_writes_to_the_bucket_on_screen(self):
        kr = make_kraken()
        kr._init_lcd()

        on_screen = None
        for temp in range(35, 55):
            before = len(kr.hid.sent)
            kr.show(k.draw_gauge(float(temp)), cache_key=temp)

            issued = kr.hid.sent[before:]
            target = [d[2] for d in issued
                      if (d[0], d[1]) == tuple(k.CMD_XFER_START)][0]
            self.assertNotEqual(
                target, on_screen,
                f"frame {temp} was written into bucket {target}, "
                f"which was on screen")
            on_screen = kr._front

    def test_alternates_between_the_two_buckets(self):
        kr = make_kraken()
        kr._init_lcd()
        for temp in range(40, 48):
            kr.show(k.draw_gauge(float(temp)), cache_key=temp)
        self.assertEqual(transfers(kr.hid), [0, 1, 0, 1, 0, 1, 0, 1])

    def test_steady_state_does_not_reallocate(self):
        """Allocation persists, so frames must not re-cut the buckets.

        The firmware will not allocate a bucket that still holds data, so a
        blind per-frame setup would fail from the third frame onward.
        """
        kr = make_kraken()
        kr._init_lcd()
        base = len(kr.hid.sent)
        for temp in range(40, 46):
            kr.show(k.draw_gauge(float(temp)), cache_key=temp)

        steady = [(d[0], d[1]) for d in kr.hid.sent[base:]]
        self.assertNotIn(tuple(k.CMD_BUCKET_SETUP), steady)
        self.assertNotIn(tuple(k.CMD_BUCKET_DELETE), steady)

    def test_a_failed_transfer_recuts_that_bucket(self):
        """Junk of unknown length must not be transferred into again."""
        kr = make_kraken()
        kr._init_lcd()
        kr.show(k.draw_gauge(40.0))

        def boom(*_a, **_kw):
            raise OSError("bulk write failed")

        kr.bulk.write = boom
        with self.assertRaises(OSError):
            kr.show(k.draw_gauge(41.0))
        self.assertNotIn(1, kr._allocated)

        kr.bulk = FakeBulk()
        base = len(kr.hid.sent)
        kr.show(k.draw_gauge(41.0))
        redone = [(d[0], d[1]) for d in kr.hid.sent[base:]]
        self.assertIn(tuple(k.CMD_BUCKET_SETUP), redone)
        self.assertIn(1, kr._allocated)

    def test_failed_flip_leaves_the_visible_frame_alone(self):
        """A refused flip must not advance _front onto a half-written buffer."""
        kr = make_kraken()
        kr._init_lcd()
        kr.show(k.draw_gauge(40.0))
        self.assertEqual(kr._front, 0)

        kr.hid.fail_switch_to = 1
        with self.assertRaises(k.DeviceError):
            kr.show(k.draw_gauge(41.0))
        self.assertEqual(kr._front, 0, "front buffer moved despite a failed flip")

        # Recovers onto the same back buffer once the device behaves.
        kr.hid.fail_switch_to = None
        kr.show(k.draw_gauge(41.0))
        self.assertEqual(kr._front, 1)


class TestPayload(unittest.TestCase):
    def test_header_then_pixels(self):
        kr = make_kraken()
        kr._init_lcd()
        kr.show(k.draw_gauge(40.0))

        header, *chunks = kr.bulk.writes
        self.assertEqual(len(header), k.BULK_HEADER_LEN)
        self.assertEqual(list(header[:12]), k.BULK_MAGIC)
        self.assertEqual(header[12], k.ASSET_STATIC)
        self.assertEqual(int.from_bytes(header[16:20], "little"), k.FRAME_BYTES)
        self.assertEqual(sum(len(c) for c in chunks), k.FRAME_BYTES)

    def test_transfer_is_bracketed_by_start_and_end(self):
        kr = make_kraken()
        kr._init_lcd()
        base = len(kr.hid.sent)
        kr.show(k.draw_gauge(40.0))

        ops = [(d[0], d[1]) for d in kr.hid.sent[base:]]
        # Steady state: transfer, then flip.  Three reports per frame.
        self.assertEqual(ops, [
            tuple(k.CMD_XFER_START),
            tuple(k.CMD_XFER_END),
            tuple(k.CMD_BUCKET_SWITCH),
        ])


class TestCaching(unittest.TestCase):
    def test_same_key_reuses_the_encoded_frame(self):
        kr = make_kraken()
        kr._init_lcd()
        frame = k.draw_gauge(42.0)

        kr.show(frame, cache_key=42)
        first = kr.bulk.total_bytes
        kr.show(frame, cache_key=42)

        # Still uploaded (the panel needs it), but not re-encoded.
        self.assertEqual(kr.bulk.total_bytes, first * 2)
        self.assertEqual(kr._frame_cache[0], 42)

    def test_new_key_replaces_the_cache(self):
        kr = make_kraken()
        kr._init_lcd()
        kr.show(k.draw_gauge(42.0), cache_key=42)
        cached = kr._frame_cache[1]
        kr.show(k.draw_gauge(60.0), cache_key=60)
        self.assertEqual(kr._frame_cache[0], 60)
        self.assertNotEqual(kr._frame_cache[1], cached)


class TestKeepalive(unittest.TestCase):
    def test_reselects_the_visible_bucket_and_nothing_else(self):
        kr = make_kraken()
        kr._init_lcd()
        kr.show(k.draw_gauge(40.0))

        base = len(kr.hid.sent)
        bulk_before = kr.bulk.total_bytes
        self.assertTrue(kr.keepalive())

        issued = kr.hid.sent[base:]
        self.assertEqual(len(issued), 1, "keepalive should be a single report")
        self.assertEqual((issued[0][0], issued[0][1]),
                         tuple(k.CMD_BUCKET_SWITCH))
        self.assertEqual(issued[0][2], k.MODE_IMAGE)
        self.assertEqual(issued[0][3], kr._front)
        self.assertEqual(kr.bulk.total_bytes, bulk_before, "keepalive sent pixels")

    def test_noop_when_the_panel_was_never_set_up(self):
        kr = make_kraken()
        self.assertFalse(kr.keepalive())
        self.assertFalse(kr.show(k.draw_gauge(40.0)))


class TestStaleReplies(unittest.TestCase):
    def test_fan_writes_do_not_desync_later_reads(self):
        """set_duty ignores its reply; the next reader must drain it first."""
        kr = make_kraken()
        kr._init_lcd()
        kr.show(k.draw_gauge(40.0))

        kr.set_duty("fan", 60)
        kr.set_duty("pump", 100)
        self.assertTrue(kr.hid.queue, "fixture should leave replies queued")

        dropped = kr.hid.stale_dropped
        self.assertTrue(kr.keepalive())
        self.assertGreater(kr.hid.stale_dropped, dropped)

    def test_every_reading_command_drains_first(self):
        for name, call in (
            ("show", lambda kr: kr.show(k.draw_gauge(40.0))),
            ("keepalive", lambda kr: kr.keepalive()),
            ("status", lambda kr: kr.status()),
        ):
            with self.subTest(command=name):
                kr = make_kraken()
                kr._init_lcd()
                kr.show(k.draw_gauge(39.0))
                kr.set_duty("fan", 50)  # leave a stale reply behind
                before = kr.hid.drained
                call(kr)
                self.assertGreater(kr.hid.drained, before,
                                   f"{name} read without draining")


class TestSpeedControl(unittest.TestCase):
    def test_message_layout(self):
        kr = make_kraken()
        kr.set_duty("fan", 60)
        msg = kr.hid.sent[-1]
        cid, _, _ = k.SPEED_CHANNELS["fan"]
        self.assertEqual(msg[0], k.CMD_SPEED_PROFILE[0])
        self.assertEqual(msg[1:4], cid)
        self.assertEqual(msg[4:4 + len(k.PROFILE_TEMPS)],
                         [60] * len(k.PROFILE_TEMPS))
        self.assertEqual(msg[4 + len(k.PROFILE_TEMPS):], [0] * 20)

    def test_duty_is_clamped_per_channel(self):
        kr = make_kraken()
        self.assertEqual(kr.set_duty("pump", 5), 20)    # pump floor
        self.assertEqual(kr.set_duty("fan", 5), 5)      # fan has no floor
        self.assertEqual(kr.set_duty("fan", 250), 100)
        self.assertEqual(kr.set_duty("fan", -10), 0)


class TestStatus(unittest.TestCase):
    def test_decodes_the_status_report(self):
        kr = make_kraken()
        st = kr.status()
        self.assertAlmostEqual(st["liquid_c"], 30.5)
        self.assertEqual(st["pump_rpm"], 0x0710)
        self.assertEqual(st["fan_rpm"], 0x0320)

    def test_firmware_fault_is_raised_not_returned(self):
        kr = make_kraken(chatty=False)
        kr.hid._respond = lambda d: kr.hid._push(
            (0x75, 0x01), extra={15: 0xFF, 16: 0xFF})
        with self.assertRaises(k.DeviceError):
            kr.status()


class TestFanCurve(unittest.TestCase):
    def test_shape(self):
        self.assertEqual(k.fan_duty(20), k.FAN_DUTY_MIN)
        self.assertEqual(k.fan_duty(k.FAN_TEMP_LOW), k.FAN_DUTY_MIN)
        self.assertEqual(k.fan_duty(k.FAN_TEMP_HIGH), k.FAN_DUTY_MAX)
        self.assertEqual(k.fan_duty(200), k.FAN_DUTY_MAX)

    def test_monotonic(self):
        duties = [k.fan_duty(t) for t in range(0, 121)]
        self.assertEqual(duties, sorted(duties))


if __name__ == "__main__":
    unittest.main()
