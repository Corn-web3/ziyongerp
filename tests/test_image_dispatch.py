from hashlib import sha256
from unittest import TestCase
from unittest.mock import Mock, patch

from backend.coze import CozeError
from backend.image_dispatch import ImageDispatch

SOURCE, HOSTED = "https://example.org/source", "https://example.org/result"


class DispatchTests(TestCase):
    def setUp(self):
        self.payload = dict(title="猫窝", mode="auto", source_image=SOURCE,
                            allow_edit=True, translate_dimensions=True, auto_edit=True)
        self.audit = dict(protocol=3, url=SOURCE, category="product", kind="original",
                          status="local_edit", operation="erase", score=90, erase_ids=[1], print_ids=[])
        self.check = dict(protocol=3, status="approved", category="product", verified=True,
                          url=HOSTED, erase_ids=[], print_ids=[], reason="通过")
        self.run = Mock(return_value=self.audit)
        self.upload = Mock(return_value=self.check)
        self.content = {SOURCE:b"photo", HOSTED:b"lossless"}
        self.row = dict(text="限时特价",box=[20,20,200,50])
        self.printed = dict(text="X01",box=[250,300,450,350])
        self.image = dict(regions=[self.row],digest=sha256(b"photo").hexdigest())
        self.after = dict(regions=[],digest=sha256(b"lossless").hexdigest())
        for key, options in (("download_image", dict(side_effect=self.content.__getitem__)),
                             ("inspect_image", dict(side_effect=lambda data:self.after if data==b"lossless" else self.image)),
                             ("has_diagonal_overlay", dict(return_value=False)),
                             ("edit_overlays", dict(return_value=b"lossless"))):
            ctx = patch("backend.image_dispatch."+key, **options)
            setattr(self, key, ctx.start())
            self.addCleanup(ctx.stop)

    def dispatch(self, retries=1):
        return ImageDispatch(self.run, self.upload, retries=retries)("process", self.payload)

    def test_recheck_only_incomplete_candidate_without_reediting(self):
        self.run.side_effect = [self.audit, self.check]
        self.upload.return_value = {**self.check,"status":"retry","verified":False}
        result = self.dispatch()
        self.assertEqual((result["kind"], result["url"], result["status"]), ("edited", HOSTED, "approved"))
        self.assertEqual(self.run.call_args.args[1]["source_image"], HOSTED)
        self.assertEqual(self.run.call_args.args[1]["mode"], "candidate")
        self.edit_overlays.assert_called_once()
        self.upload.assert_called_once_with(b"lossless", "猫窝")

    def test_candidate_rejection_or_disabled_retry_is_final(self):
        for status, retries in (("review",1), ("rejected",1), ("retry",0)):
            self.run.reset_mock()
            self.upload.return_value = {**self.check, "status":status, "verified":False}
            self.assertEqual(self.dispatch(retries)["status"], "rejected")
            self.run.assert_called_once()

    def test_physical_print_kept_and_ocr_ids_passed_in_order(self):
        self.image.update(regions=[self.row, self.printed])
        self.audit.update(print_ids=[2])
        self.after.update(regions=[self.printed])
        self.assertEqual(self.dispatch()["kind"], "edited")
        self.edit_overlays.assert_called_once_with(b"photo", self.image, [self.row], [self.printed])
        self.assertEqual(self.run.call_args.args[1]["ocr"][1]["id"], 2)
        self.assertNotIn("id", self.printed)
        self.audit.update(status="approved", verified=True, erase_ids=[], print_ids=[1,2])
        self.assertEqual(self.dispatch()["kind"], "original")
        self.edit_overlays.assert_called_once()

    def test_no_coverage_conflicts_boolean_ids_or_unlocated_text(self):
        for ids in [[], [True], [2], [1,1], ["1"]]:
            self.audit.update(erase_ids=ids)
            self.assertEqual(self.dispatch()["status"], "rejected")
        self.edit_overlays.assert_not_called()
        self.upload.assert_not_called()

    def test_scene_requires_independent_checks_and_matching_ocr(self):
        scene = dict(kind="generated", category="scene", status="approved", url=HOSTED, verified=True)
        call = ImageDispatch(self.run, self.upload)
        self.run.return_value = scene
        self.assertEqual(call("generate",self.payload)["status"],"rejected")
        self.run.return_value = dict(scene, auto_verified=True)
        self.assertEqual(call("generate",self.payload)["status"],"approved")
        self.after.update(regions=[self.row])
        self.run.side_effect = [dict(scene, auto_verified=True), dict(self.audit,url=HOSTED)]
        self.assertEqual(call("generate",self.payload)["status"],"rejected")

    def test_local_disagreement_or_disabled_edits_never_upload(self):
        self.audit.update(status="approved",verified=True)
        self.assertEqual(self.dispatch()["status"], "rejected")
        self.audit.update(status="local_edit",verified=False)
        self.after.update(regions=[self.row])
        self.assertEqual(self.dispatch()["status"], "rejected")
        self.after.update(regions=[])
        self.payload.update(allow_edit=False)
        self.assertEqual(self.dispatch()["status"], "rejected")
        self.upload.assert_not_called()

    def test_candidate_with_unresolved_text_or_modified_hosted_file(self):
        self.check.update(erase_ids=[1])
        self.assertEqual(self.dispatch()["status"], "rejected")
        self.check.update(erase_ids=[])
        self.content[HOSTED]=b"changed"
        self.assertEqual(self.dispatch()["status"], "rejected")

    def test_diagonal_watermark_blocks_original_edit_and_scene_without_upload(self):
        self.has_diagonal_overlay.return_value = True
        self.assertEqual(self.dispatch()["status"], "rejected")
        self.edit_overlays.assert_not_called()
        self.has_diagonal_overlay.side_effect = [False, True]
        self.assertEqual(self.dispatch()["status"], "rejected")
        self.upload.assert_not_called()
        self.has_diagonal_overlay.side_effect = None
        self.run.return_value = dict(kind="generated", category="scene", status="approved", url=HOSTED,
                                     verified=True, auto_verified=True)
        self.assertEqual(ImageDispatch(self.run, self.upload)("generate", self.payload)["status"], "rejected")

    def test_missing_upload_scope_and_stale_workflow(self):
        self.upload.side_effect = CozeError("denied", coze_code="4101")
        self.assertIn("uploadFile", self.dispatch()["reason"])
        self.audit.pop("protocol")
        self.assertEqual(self.dispatch()["status"], "rejected")
        self.upload.assert_called_once()
