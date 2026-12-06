from unittest import TestCase
from unittest.mock import Mock, patch

from backend.coze import CozeError
from backend.image_dispatch import ImageDispatch

SOURCE, HOSTED = "https://example.org/source", "https://example.org/result"


class DispatchTests(TestCase):
    def setUp(self):
        self.payload = dict(title="猫窝", mode="auto", source_image=SOURCE,
                            allow_edit=True, translate_dimensions=True, auto_edit=True)
        self.audit = dict(protocol=2, url=SOURCE, category="product", kind="original",
                          status="local_edit", operation="erase", score=90, numbers=[], regions=[])
        self.check = dict(protocol=2, status="approved", category="product", verified=True,
                          url=HOSTED, numbers=[], reason="通过")
        self.run = Mock(return_value=self.audit)
        self.upload = Mock(return_value=self.check)
        self.content = {SOURCE:b"photo", HOSTED:b"lossless"}
        self.image = dict(role="overlay", numbers=[], text="限时特价", translate=False)
        self.after = dict(role="plain", numbers=[], text="", translate=False)
        for key, options in (("download_image", dict(side_effect=self.content.__getitem__)),
                             ("inspect_image", dict(side_effect=lambda data:self.after if data==b"lossless" else self.image)),
                             ("edit_image", dict(return_value=b"lossless"))):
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
        self.edit_image.assert_called_once()
        self.upload.assert_called_once_with(b"lossless", "猫窝")

    def test_candidate_rejection_or_disabled_retry_is_final(self):
        for status, retries in (("review",1), ("rejected",1), ("retry",0)):
            self.run.reset_mock()
            self.upload.return_value = {**self.check, "status":status, "verified":False}
            self.assertEqual(self.dispatch(retries)["status"], "review")
            self.run.assert_called_once()

    def test_source_missed_chinese_units_and_english_original(self):
        self.image.update(role="dimensions", translate=True, numbers=["32","62"])
        self.audit.update(category="dimensions",status="approved",verified=True,numbers=["62","32"])
        self.after.update(role="dimensions",numbers=["62","32"])
        self.check.update(numbers=["32","62"])
        self.assertEqual(self.dispatch()["kind"], "translated")
        self.edit_image.assert_called_once_with(b"photo", self.image, translate=True, targets=None)
        self.image.update(translate=False)
        self.assertEqual(self.dispatch()["kind"], "original")
        self.edit_image.assert_called_once()

    def test_local_disagreement_or_disabled_edits_never_upload(self):
        self.audit.update(status="approved",verified=True)
        self.assertEqual(self.dispatch()["status"], "review")
        self.audit.update(status="local_edit",verified=False)
        self.after.update(role="overlay")
        self.assertEqual(self.dispatch()["status"], "review")
        self.after.update(role="plain")
        self.payload.update(allow_edit=False)
        self.assertEqual(self.dispatch()["status"], "review")
        self.upload.assert_not_called()

    def test_dimension_mismatch_outside_dimensions_and_modified_hosted_file(self):
        self.check.update(numbers=["52"])
        self.assertEqual(self.dispatch()["status"], "review")
        self.check.update(numbers=[])
        self.content[HOSTED]=b"changed"
        self.assertEqual(self.dispatch()["status"], "review")

    def test_missing_upload_scope_and_stale_workflow(self):
        self.upload.side_effect = CozeError("denied", coze_code="4101")
        self.assertIn("uploadFile", self.dispatch()["reason"])
        self.audit.pop("protocol")
        self.assertEqual(self.dispatch()["status"], "review")
        self.upload.assert_called_once()
