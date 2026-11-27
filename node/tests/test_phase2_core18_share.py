"""Phase-2 core fixes, round 18 (share.py): one test per item fixed from the round-9 reports - "TEST critic saturday"
W1 (= "TEST core" D1), G1, GV1, L1, CL1; "TEST core" D2 (= critic evening P3-1), D3 (= critic evening P3-2 and pages
defect 4; with critic evening P3-5), D4; critic evening P3-3, P3-4, P3-6, P3-8 (its line's half; the host's look as
it starts is in test_phase2_core18_host), P3-9 (the restored Give's words). Each test fails on share.py.bak18 (the
copy from before these fixes); the few marked GUARD pass on both and keep behaviour that must not change.

  D:\\ComfyUI_windows_portable\\python_embeded\\python.exe node\\tests\\test_phase2_core18_share.py [-v]

A FAKE clock and fake effects (test_phase2_core17_share's). No sockets, no processes, nothing outside a
throwaway folder."""
from __future__ import annotations

import json
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
NODE = os.path.dirname(HERE)
for p in (HERE, NODE):
    if p not in sys.path:
        sys.path.insert(0, p)

import share  # noqa: E402
from test_phase2_core15_share import CUDA_FAIL  # noqa: E402
from test_phase2_core17_share import B17  # noqa: E402
from test_phase2_share import M, PORT, item  # noqa: E402

TRAP = re.compile(r"busy|try again in a moment|\bthink|\btools?\b", re.I)
GONE = "The RTX 5070 Ti went offline. Turns on it are paused"
ASYNC = ("\nCUDA kernel errors might be asynchronously reported at some other API call, so the stacktrace below might be "
         "incorrect.\nFor debugging consider passing CUDA_LAUNCH_BLOCKING=1\nCompile with `TORCH_USE_CUDA_DSA` to enable "
         "device-side assertions.\n")


def acc(err, name):
    """torch >= 2.8 wording: torch.AcceleratorError with the cudaError name."""
    return (f"torch.AcceleratorError: CUDA error: {err}\nSearch for `{name}' in https://docs.nvidia.com/cuda/"
            "cuda-runtime-api/group__CUDART__TYPES.html for more information." + ASYNC)


# CUDA errors after which the CUDA context - and so the engine - still works: a node, the install, the workflow
NOT_STICKY = (
    "RuntimeError: CUDA error: no kernel image is available for execution on the device" + ASYNC,
    acc("no kernel image is available for execution on the device", "cudaErrorNoKernelImageForDevice"),
    "RuntimeError: CUDA error: invalid device function" + ASYNC,
    "RuntimeError: CUDA error: invalid device ordinal" + ASYNC,
    "RuntimeError: CUDA error: invalid configuration argument" + ASYNC,
    acc("invalid argument", "cudaErrorInvalidValue"),
    "RuntimeError: CUDA error: operation not supported" + ASYNC,
    acc("operation not supported on this device", "cudaErrorNotSupported"),
    "RuntimeError: CUDA error: too many resources requested for launch" + ASYNC,
    acc("too many resources requested for launch", "cudaErrorLaunchOutOfResources"),
    "RuntimeError: CUDA error: the provided PTX was compiled with an unsupported toolchain." + ASYNC,
    "RuntimeError: CUDA error: a PTX JIT compilation failed" + ASYNC,
    "RuntimeError: CUDA error: named symbol not found" + ASYNC,
    "RuntimeError: CUDA error: CUBLAS_STATUS_NOT_SUPPORTED when calling `cublasLtMatmul( ltHandle, computeDesc.descriptor()"
    ", &alpha_val, mat1_ptr, Adesc.descriptor(), mat2_ptr, Bdesc.descriptor(), &beta_val, result_ptr)`",
    "RuntimeError: CUDA error: CUBLAS_STATUS_INVALID_VALUE when calling `cublasGemmEx( handle, opa, opb, m, n, k, &falpha, "
    "a, CUDA_R_16F, lda, b, CUDA_R_16F, ldb, &fbeta, c, CUDA_R_16F, ldc, CUDA_R_32F, CUBLAS_GEMM_DEFAULT_TENSOR_OP)`",
    "RuntimeError: CUDA error: CUBLAS_STATUS_ALLOC_FAILED when calling `cublasCreate(handle)`",
    "RuntimeError: CUDA error: CUBLAS_STATUS_ARCH_MISMATCH when calling `cublasGemmEx( handle, ...)`",
    "RuntimeError: cudaErrorSymbolNotFound: named symbol not found on the device",
    "RuntimeError: cudaErrorUnsupportedPtxVersion (device kernel)",
)
# ... and the ones that leave it broken (sticky errors, the driver, the device): a fresh ComfyUI
STICKY = (
    "RuntimeError: CUDA error: device-side assert triggered" + ASYNC,
    acc("an illegal memory access was encountered", "cudaErrorIllegalAddress"),
    "RuntimeError: CUDA error: unspecified launch failure" + ASYNC,
    "RuntimeError: CUDA error: misaligned address" + ASYNC,
    "RuntimeError: CUDA error: an illegal instruction was encountered" + ASYNC,
    "RuntimeError: CUDA error: the launch timed out and was terminated" + ASYNC,
    "RuntimeError: CUDA error: uncorrectable ECC error encountered" + ASYNC,
    "RuntimeError: CUDA error: CUDA-capable device(s) is/are busy or unavailable" + ASYNC,
    "RuntimeError: CUDA driver error: unknown error",
    "RuntimeError: CUDA error: CUBLAS_STATUS_EXECUTION_FAILED when calling `cublasSgemm( handle, opa, opb, m, n, k)`",
    "RuntimeError: cuDNN error: CUDNN_STATUS_EXECUTION_FAILED",
    "RuntimeError: NVML_SUCCESS == r INTERNAL ASSERT FAILED at \"c10\\cuda\\CUDACachingAllocator.cpp\":1154, please "
    "report a bug to PyTorch.",
)
OTHER_DEVICE = "RuntimeError: cuDNN error: CUDNN_STATUS_NOT_SUPPORTED. This error may appear if you passed in a non-contiguous input."


class B18(B17):
    def pair(self, text, gap=20):
        """Two pictures of the holder's fail with that text, `gap` seconds apart: (the engine was given back, the first
        failure read the cards)."""
        self.a_holds_b_waits()
        looked = self.b.engine_error(PORT, text, "x1")
        self.clock.advance(gap)
        self.b.engine_error(PORT, text, "x2")
        return PORT in self.eff.released, looked

    def mine(self, person, card="gpu0"):
        return next(e for e in self.cardv(person, card)["line"] if e["you"])


# ============================================================================ critic saturday W1 = TEST core D1
class NonStickyCudaNeverCounts(B18):
    def test_w1_d1_a_cuda_error_that_leaves_the_engine_working_never_gives_it_back(self):
        for text in NOT_STICKY:
            for gap in (5, 20, share.DEVICE_LOOK_S + 10, share.DEVICE_BLIP_S - 30):
                with self.subTest(text=text[:70], gap=gap):
                    self.setUp()
                    released, looked = self.pair(text, gap)
                    self.assertFalse(released, f"a node's own CUDA error restarted the guest's ComfyUI: {text[:80]}")
                    self.assertTrue(looked, "it no longer reads the cards (a drop may say anything)")
                    self.assertFalse(self.turn().restarting)

    def test_w1_d1_a_custom_node_with_no_kernel_for_this_card_never_ends_the_turn(self):
        t = self.a_holds_b_waits()
        for k in range(4):
            self.b.engine_error(PORT, NOT_STICKY[0], f"k{k}a")
            self.clock.advance(15)
            self.b.engine_error(PORT, NOT_STICKY[0], f"k{k}b")
            self.clock.advance(share.DEVICE_LOOK_S + 5)
        self.assertIs(self.turn(), t)
        self.assertEqual(self.eff.released, [])
        self.assertEqual(self.notes("a", "engine_restarting"), [])
        self.assertEqual(self.notes("host", "offline_window"), [])

    def test_w1_guard_a_sticky_error_still_gets_a_fresh_comfyui(self):
        """GUARD: device-side asserts, illegal addresses, launch failures, ECC, the driver, NVML still give it back."""
        for text in STICKY:
            with self.subTest(text=text[:70]):
                self.setUp()
                released, _ = self.pair(text)
                self.assertTrue(released, f"a broken engine wasn't given back: {text[:80]}")


# ============================================================================ critic evening P3-3
class BlipAfterAnotherRead(B18):
    def test_p3_3_a_read_for_another_device_error_doesnt_delay_the_real_blip(self):
        self.a_holds_b_waits()
        self.assertTrue(self.b.engine_error(PORT, OTHER_DEVICE, "w1"))   # (reads the cards: the card is there)
        self.clock.advance(10)
        self.assertFalse(self.b.engine_error(PORT, CUDA_FAIL, "b1"))     # (no second read inside the minute)
        self.assertEqual(self.eff.released, [], "one broken failure gave the engine back")
        self.clock.advance(10)
        self.b.engine_error(PORT, CUDA_FAIL, "b2")
        self.assertEqual(self.eff.released, [PORT], "the second broken failure 20 s after a read gave nothing back")

    def test_p3_3_guard_a_read_that_found_the_card_gone_never_counts(self):
        """GUARD: inside the minute after a read that found the card missing, nothing more happens."""
        self.a_holds_b_waits()
        self.drop()
        self.assertTrue(self.b.engine_error(PORT, CUDA_FAIL, "g1"))
        self.assertEqual(self.state(), "error")
        self.clock.advance(10)
        self.assertFalse(self.b.engine_error(PORT, CUDA_FAIL, "g2"))
        self.assertEqual(self.b.cards["gpu0"].dev_errors, [])


# ============================================================================ critic saturday G1
class IdleWhileTheOwnersPicturesRun(B18):
    def test_g1_idle_doesnt_run_while_her_clock_is_paused_and_restarts_from_the_unpause(self):
        self.set(turn_minutes=60, idle_minutes=3, warn_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.tick(30)
        self.show([item("own1")], [])                             # the owner's own pictures: her clock pauses
        self.assertIsNotNone(self.turn().pause_since)
        self.assertIs(self.cardv("a")["holder"]["clock_paused"], True)
        for _ in range(10):                                       # 5 minutes of his pictures
            self.tick(0.5 * M)
            self.assertEqual(self.holder(), "a", "idle ended her turn while every page said her clock was paused")
        self.show([], [])                                         # his pictures are done
        self.tick(2.5 * M)
        self.assertEqual(self.holder(), "a", "idle counted from before the pause")
        self.tick(0.6 * M)
        self.assertEqual(self.holder(), "b")
        self.assertIn("someone was waiting", self.notes("a", "turn_ended")[-1]["text"])

    def test_g1_guard_without_his_pictures_idle_still_hands_it_on(self):
        """GUARD"""
        self.set(turn_minutes=60, idle_minutes=3, warn_minutes=0)
        self.join("a")
        self.start("a")
        self.join("b")
        self.tick(3.1 * M)
        self.assertEqual(self.holder(), "b")


# ============================================================================ TEST core D2 = critic evening P3-1
class MoveWhileTheCardWaitsForARestoredPlace(B18):
    def restored(self):
        self.with_home()
        self.a_holds_b_waits()
        self.join("c")
        self.join("d")
        b2 = self.restart()
        b2.engine_up("gpu0", PORT, PORT + 1000)
        for p in ("b", "c", "d"):
            b2.seen(p)                                            # they check in; Ann hasn't yet
        self.assertIsNone(self.holder())
        v = self.cardv("host", owner=True)
        self.assertEqual((v["holder"]["id"], v["holder"]["restored"]), ("a", True))
        self.assertEqual([(e["id"], e["position"]) for e in v["line"]], [("b", 1), ("c", 2), ("d", 3)])
        return b2

    def move(self, b2, who, to):
        s, j = b2.admin_action({"action": "move", "ticket": b2._ticket_of(who, "gpu0").id, "to": to})
        self.assertEqual(s, 200, j)

    def shown(self):
        v = self.cardv("host", owner=True)
        return v["holder"] and v["holder"]["id"], [(e["id"], e["position"]) for e in v["line"]]

    def test_d2_to_counts_the_shown_line_and_the_card_still_waits_for_her(self):
        b2 = self.restored()
        self.move(b2, "d", 2)
        self.assertIsNone(self.holder(), "the owner's Move gave the card past Ann's restored place")
        self.assertEqual(self.shown(), ("a", [("b", 1), ("d", 2), ("c", 3)]))
        self.assertEqual(self.notes("d", "moved")[-1]["text"], "The owner moved you to 2nd in line for the RTX 5070 Ti.")
        b2.seen("a")
        self.assertEqual(self.holder(), "a")

    def test_d2_moving_the_last_or_first_keeps_her_too(self):
        b2 = self.restored()
        self.move(b2, "b", 3)
        self.assertEqual(self.shown(), ("a", [("c", 1), ("d", 2), ("b", 3)]))
        self.move(b2, "d", 1)
        self.assertEqual(self.shown(), ("a", [("d", 1), ("c", 2), ("b", 3)]))
        self.assertIsNone(self.holder())
        self.assertEqual(self.notes("d", "moved")[-1]["text"], "The owner moved you to 1st in line for the RTX 5070 Ti.")

    def test_d2_her_own_place_moved_to_1st_stays_waited_for(self):
        b2 = self.restored()
        self.move(b2, "a", 1)
        self.assertIsNone(self.holder())
        self.assertEqual(self.shown()[0], "a")

    def test_d2_guard_give_turn_now_is_the_way_past_her(self):
        """GUARD"""
        b2 = self.restored()
        s, j = b2.admin_action({"action": "give_turn", "card": "gpu0", "person": "c"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.holder(), "c")


# ============================================================================ TEST core D3 = critic evening P3-2 + P3-5
class CardDropDuringItsOwnEnding(B18):
    def test_d3_a_done_drain_hit_by_a_drop_is_told_turns_are_paused_and_nothing_more(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.show([item("ra", "a")], [])                          # her last picture is let finish
        s, j = self.b.done("a", "gpu0")
        self.assertEqual(s, 200, j)
        self.assertEqual(self.turn().drain["reason"], "done")
        self.drop()
        self.b.ensure_cards(force=True)
        self.assertEqual([n["text"] for n in self.notes("a", "card_problem")], [GONE + "."],
                         "a turn that was already ending was promised time owed or a place")
        self.assertEqual([n["text"] for n in self.notes("b", "card_problem")], [GONE + "; your place in line is kept."])
        self.assertEqual([n["text"] for n in self.notes("host", "card_problem")], [GONE + "."],
                         "the owner hears 'time is owed' with nobody owed")
        h = self.cardv("a")["holder"]
        self.assertTrue(h["you"])
        self.assertIs(h["problem_drain"], False)
        self.assertIs(self.cardv("a")["problem"], True)

    def test_d3_the_owners_end_turn_too(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.show([item("ra", "a")], [])
        s, j = self.b.admin_action({"action": "end_turn", "card": "gpu0"})
        self.assertEqual(s, 200, j)
        self.drop()
        self.b.ensure_cards(force=True)
        self.assertEqual([n["text"] for n in self.notes("a", "card_problem")], [GONE + "."])

    def test_d3_a_running_turn_ended_by_the_drop_reads_problem_drain(self):
        self.a_holds_b_waits()
        self.deferred()                                           # (its drain step hasn't run yet)
        self.drop()
        self.b.ensure_cards(force=True)
        h = self.cardv("a")["holder"]
        self.assertEqual((h["you"], h["problem_drain"]), (True, True))
        self.assertEqual([n["text"] for n in self.notes("host", "card_problem")], [GONE + "; time is owed."])
        self.run_deferred()

    def test_p3_5_nobody_owed_the_owner_hears_no_time_owed(self):
        self.set(turn_minutes=15, idle_minutes=0)
        self.owner("use_now", how="now")
        self.join("b")                                            # waits behind his hold: owed nothing
        self.drop()
        self.b.ensure_cards(force=True)
        self.assertEqual([n["text"] for n in self.notes("host", "card_problem")], [GONE + "."])
        self.assertEqual([n["text"] for n in self.notes("b", "card_problem")], [GONE + "; your place in line is kept."])

    def test_d3_guard_a_blocked_drain_keeps_its_place_words(self):
        """GUARD: a blocked person keeps their place (no minutes)."""
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.show([item("ra", "a")], [])
        self.deferred()                                           # (the block's drain step hasn't run yet)
        s, j = self.b.put_person("a", {"blocked_until": "manual"})
        self.assertEqual(s, 200, j)
        self.assertEqual(self.turn().drain["reason"], "blocked")
        self.drop()
        self.b.ensure_cards(force=True)
        self.assertEqual([n["text"] for n in self.notes("a", "card_problem")], [GONE + "; your place in line is kept."])
        self.run_deferred()


# ============================================================================ TEST core D4
class BlipWithMoreThanTheSavedLimit(B18):
    def test_d4_the_running_picture_is_kept_first_and_she_hears_what_couldnt_be(self):
        self.a_holds_b_waits()
        self.eff.running = [item("r0", "a")]
        self.eff.pending = [item(f"p{i}", "a") for i in range(22)]
        self.assertTrue(self.b.engine_error(PORT, CUDA_FAIL, "f1"))
        self.clock.advance(20)
        self.b.engine_error(PORT, CUDA_FAIL, "f2")
        self.assertEqual(self.eff.released, [PORT])
        ids = [s["prompt_id"] for s in self.b.saved[("a", "gpu0")]]
        self.assertEqual(len(ids), share.SAVED_PER_CARD)
        self.assertNotIn(ids[0], {f"p{i}" for i in range(22)}, "the running picture wasn't kept (first)")
        self.assertEqual(ids[1:], [f"p{i}" for i in range(share.SAVED_PER_CARD - 1)])
        self.assertEqual(self.eff.interrupted, ["r0"])
        n = self.notes("a", "saved_failed")
        self.assertEqual(len(n), 1, "she wasn't told 3 pictures couldn't be kept")
        self.assertEqual((n[0]["lost"], n[0]["reason"]), (3, "limit"))
        self.assertEqual(n[0]["text"], "The RTX 5070 Ti's picture engine is starting fresh: 3 pictures of yours couldn't "
                                       "be kept (20 saved pictures is the most per card), so they were cancelled.")
        self.assertNotRegex(n[0]["text"], TRAP)

    def test_d4_guard_under_the_limit_nothing_is_said(self):
        """GUARD"""
        self.a_holds_b_waits()
        self.eff.running = [item("r0", "a")]
        self.eff.pending = [item("p0", "a"), item("p1", "a")]
        self.b.engine_error(PORT, CUDA_FAIL, "f1")
        self.clock.advance(20)
        self.b.engine_error(PORT, CUDA_FAIL, "f2")
        self.assertEqual(len(self.b.saved[("a", "gpu0")]), 3)
        self.assertEqual(self.notes("a", "saved_failed"), [])


# ============================================================================ critic evening P3-4
class BackPositionWhileDraining(B18):
    def given_then(self):
        """Ann's turn given to Cat (Ann: a hand-back, 1st); Cat's given turn runs a picture (let it finish)."""
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.join("c")
        self.give("c")
        self.start("c")
        self.show([item("rc", "c")], [])

    def test_p3_4_a_bump_behind_an_older_hand_back_reads_2nd_while_it_drains(self):
        self.given_then()
        self.owner("use_now")                                     # (after her picture: it drains meanwhile)
        h = self.cardv("c")["holder"]
        self.assertEqual((h["you"], h["bumping"], h["back_position"]), (True, "bumped", 2))
        self.assertIsNone(self.cardv("b")["holder"]["back_position"], "another viewer's place")
        self.show([], [])                                         # her picture ends: the notice says the same
        n = self.notes("c", "bumped")[-1]
        self.assertIn("You're 2nd in line when it's back", n["text"])

    def test_p3_4_a_given_turn_counts_after_whom_he_gave_it_to(self):
        self.given_then()
        self.give("b")
        h = self.cardv("c")["holder"]
        self.assertEqual((h["bumping"], h["back_position"]), ("given", 2))
        self.show([], [])
        self.assertIn("You're 2nd in line after them", self.notes("c", "bumped")[-1]["text"])

    def test_p3_4_alone_it_is_1st(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.show([item("ra", "a")], [])
        self.join("c")
        self.give("c")
        self.assertEqual(self.cardv("a")["holder"]["back_position"], 1)
        self.assertIsNone(self.cardv("host", owner=True)["holder"]["back_position"])


# ============================================================================ critic evening P3-6
class PicturesOffCode(B18):
    def test_p3_6_can_use_nothing_has_its_own_no_eta_code(self):
        self.a_holds_b_waits()
        self.join("c")
        for who, cu in (("b", "nothing"), ("c", "chat")):
            s, j = self.b.put_person(who, {"can_use": cu})
            self.assertEqual(s, 200, j)
        why = {e["id"]: e["no_eta"] for e in self.cardv("host", owner=True)["line"]}
        self.assertEqual(why, {"b": "pictures_off", "c": "chat_only"})


# ============================================================================ critic evening P3-8
class OwnerKeptSurvivesARestart(B18):
    def kept(self):
        self.with_home()
        self.a_holds_b_waits()
        self.drop()
        self.b.ensure_cards(force=True)
        self.b.engine_kept_by_owner(PORT, "offline", pid=4321)   # (host.py's look: his window holds it)
        self.door_goes_down()
        self.back()
        s, j = self.b.check_again("b", "gpu0")
        self.assertEqual((s, j["state"]), (200, "error"))

    def after(self, b2):
        self.assertEqual(b2.owner_kept_ports(), {PORT: 4321}, "the broken ComfyUI his window holds was forgotten")
        own = self.cardv("host", owner=True)
        self.assertEqual((own["state"], own["problem"]), ("error", True))
        self.assertIn("close your own ComfyUI window on it", own["why"])
        self.assertEqual(len(self.notes("host", "offline_window")), 1, "he isn't told again to close it")
        for p in ("a", "b"):
            b2.seen(p)
        self.assertIsNone(self.holder(), "a restored turn was offered on the ComfyUI his window holds")
        self.assertEqual(self.eff.turn_starts, [])
        b2.owner_kept_gone(PORT)                                  # (host.py's look: it has gone)
        self.assertEqual(self.holder(), "a")
        self.assertEqual(self.notes("host", "offline_window"), [])

    def test_p3_8_a_restart_keeps_it(self):
        self.kept()
        self.eff.turn_starts.clear()
        self.after(self.restart())

    def test_p3_8_a_crash_keeps_it(self):
        self.kept()
        self.tick(share.PERSIST_DEBOUNCE_S + 1)
        self.clock.advance(60)                                    # (no closing, no shutdown)
        self.eff.turn_starts.clear()
        self.b = self.other_board()
        self.after(self.b)

    def test_p3_8_with_nobody_in_a_line_an_old_file_still_has_it(self):
        self.with_home()
        self.b.engine_kept_by_owner(PORT, "blip", pid=77)
        self.tick(share.PERSIST_DEBOUNCE_S + 1)
        with open(os.path.join(self.home, share.LINE_FILE), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["owner_kept"], {"gpu0": [PORT, 77, "blip"]})
        self.clock.advance(share.LINE_MAX_AGE_S + 30 * M)         # (nothing written meanwhile: nobody in a line)
        self.b = self.other_board()
        self.assertEqual(self.b.owner_kept_ports(), {PORT: 77})
        self.join("a")
        self.assertIsNone(self.holder(), "a turn was offered on the broken ComfyUI his window holds")
        self.assertEqual(self.state(), "error")

    def test_p3_8_guard_a_day_old_file_doesnt(self):
        """GUARD"""
        self.with_home()
        self.b.engine_kept_by_owner(PORT, "blip", pid=77)
        self.tick(share.PERSIST_DEBOUNCE_S + 1)
        self.clock.advance(share.OWNER_KEPT_KEEP_S + 1 if hasattr(share, "OWNER_KEPT_KEEP_S") else 86401)
        self.b = self.other_board()
        self.assertEqual(self.b.owner_kept_ports(), {})


# ============================================================================ critic evening P3-9
class RestoredGiveWords(B18):
    def test_p3_9_after_a_restart_the_given_away_person_hears_why(self):
        self.with_home()
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.join("c")
        self.show([item("ra", "a")], [])                          # Ann's last picture is let finish ...
        self.give("c")                                            # ... as the owner gives the turn to Cat
        self.assertEqual(self.notes("a", "bumped"), [])           # (said at the drain's end - which never came)
        b2 = self.restart()
        n = self.notes("a", "bumped")
        self.assertEqual(len(n), 1, "after the restart Ann reads 'held for Cat' with no reason")
        tk = b2._ticket_of("a", "gpu0")
        self.assertEqual(n[0]["text"], "The owner gave the RTX 5070 Ti to Cat, so your turn is paused. You're next after "
                                       f"them, with {tk.saved_minutes} minutes still yours.")
        self.assertEqual((n[0]["by"], n[0]["saved_minutes"]), ("owner", tk.saved_minutes))
        self.assertNotRegex(n[0]["text"], TRAP)
        b2.seen("a")
        b2.seen("c")
        self.assertEqual(self.holder(), "c")
        self.assertEqual(len(self.notes("a", "bumped")), 1, "told twice")

    def test_p3_9_guard_a_plain_bump_isnt_told_given(self):
        """GUARD"""
        self.with_home()
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.show([item("ra", "a")], [])
        self.owner("use_now")
        self.restart()
        self.assertEqual([n for n in self.notes("a", "bumped") if "gave" in n["text"]], [])


# ============================================================================ critic saturday GV1
class GivenFirstInTheLine(B18):
    def test_gv1_a_give_while_gaming_reads_1st(self):
        self.a_holds_b_waits()
        self.join("c")
        self.owner("gaming")                                      # Ann: a hand-back, first when it's back
        self.give("c")
        v = self.cardv("host", owner=True)
        self.assertEqual([(e["id"], e["position"]) for e in v["line"]], [("c", 1), ("a", 2), ("b", 3)])
        self.assertEqual(self.mine("c")["position"], 1)
        self.assertEqual(self.mine("a")["position"], 2, "the hand-back still reads 'first when it's back'")
        s, j = self.b.join("c", "gpu0")
        self.assertEqual((s, j["position"]), (200, 1))
        self.owner("give_back")
        self.assertEqual(self.holder(), "c")

    def test_gv1_a_give_while_the_turn_before_drains_is_estimated_first(self):
        self.a_holds_b_waits(finish="let_finish", finish_max_minutes=5)
        self.join("c")
        self.show([item("ra", "a")], [])
        self.give("c")
        line = {e["id"]: e for e in self.cardv("host", owner=True)["line"]}
        self.assertEqual((line["c"]["position"], line["b"]["position"]), (1, 2))
        self.assertLess(line["c"]["eta"][1], line["b"]["eta"][1])

    def test_gv1_a_give_while_paused(self):
        self.a_holds_b_waits()
        self.join("c")
        self.owner("pause")
        self.b.done("a", "gpu0")
        self.give("c")
        self.assertEqual([(e["id"], e["position"]) for e in self.cardv("host", owner=True)["line"]],
                         [("c", 1), ("b", 2)])


# ============================================================================ critic saturday L1
class VipPassesOnlyForWhoCanHaveIt(B18):
    def test_l1_an_away_vip_at_the_front_passes_nobody(self):
        self.set(turn_minutes=15, idle_minutes=0, vip_ahead=True, vip_max_pass=2)
        self.vip("b", "d")
        self.owner("use_now", how="now")
        self.join("a")                                            # a regular, passed once already today
        self.join("b", present=False)                             # a VIP whose computer stops checking in
        self.join("c")
        self.join("d")                                            # another VIP
        self.b._ticket_of("a", "gpu0").passes = 1
        self.tick(share.AWAY_S + 1)
        self.assertEqual(self.b._ticket_of("b", "gpu0").state, "away")
        shown = [(e["id"], e["position"]) for e in self.cardv("host", owner=True)["line"]]
        self.assertEqual(shown, [("b", 1), ("d", 2), ("a", 3), ("c", 4)])
        self.assertEqual(self.mine("a")["position"], 3, "Ann reads next among those here, but Dan gets the card")
        self.owner("give_back")
        self.assertEqual(self.holder(), "d")


# ============================================================================ critic saturday CL1
class ClosingWordsForARemovedPlace(B18):
    def test_cl1_a_place_the_owner_removed_during_the_drain_isnt_promised(self):
        self.with_home()
        self.set(turn_minutes=10, idle_minutes=0, warn_minutes=1, finish="let_finish", finish_max_minutes=10,
                 leftovers="save")
        self.join("a")
        self.start("a")
        self.submit("a")
        self.submit("a")
        self.show([item("pa1", "a")], [item("pa2", "a")])
        self.join("b")
        for _ in range(70):                                       # her time runs out, her picture still running
            self.tick(10)
        self.assertEqual(self.turn().drain["reason"], "time")
        s, j = self.b.admin_action({"action": "remove", "card": "gpu0", "ticket": self.b._ticket_of("a", "gpu0").id})
        self.assertEqual(s, 200, j)
        self.assertTrue(self.b.closing_notice())
        said = self.closing("a")
        self.assertEqual(len(said), 1)
        self.assertNotIn("keep your place", said[0], "promised a place the restart doesn't keep")
        self.b.shutdown()
        self.clock.advance(5)
        self.b = self.other_board()
        self.assertIsNone(self.b._ticket_of("a", "gpu0"))

    def test_cl1_guard_without_the_remove_the_place_is_promised(self):
        """GUARD"""
        self.with_home()
        self.set(turn_minutes=10, idle_minutes=0, warn_minutes=1, finish="let_finish", finish_max_minutes=10,
                 leftovers="save")
        self.join("a")
        self.start("a")
        self.submit("a")
        self.submit("a")
        self.show([item("pa1", "a")], [item("pa2", "a")])
        self.join("b")
        for _ in range(70):
            self.tick(10)
        self.assertTrue(self.b.closing_notice())
        self.assertIn("keep your place", self.closing("a")[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
