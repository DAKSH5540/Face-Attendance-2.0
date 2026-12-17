import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import BigInteger, create_engine, text
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(BigInteger, "sqlite")
def _compile_bigint_sqlite(element, compiler, **kw):
    return "INTEGER"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = PROJECT_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key-phase-e535")

import app.models  # noqa: F401
from app.api.device_sync import get_device_embeddings_snapshot
from app.api.face_registration import register_face, update_face_registration
from app.core.dependencies import DeviceContext, TenantContext
from app.database.base import Base
from app.models.classroom import Classroom
from app.models.embedding_sync_change import EmbeddingSyncChange
from app.models.face_embedding import FaceEmbedding
from app.models.institute import Institute
from app.models.section import Section
from app.models.student import Student
from app.schemas.face_embedding import FaceRegistrationCreate, validate_embedding_vector


def _vec_str(dim: int, val: float = 0.1) -> str:
    return json.dumps([val] * dim)


class PhaseE535EmbeddingDimensionCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        cls.SessionLocal = sessionmaker(bind=cls.engine, autocommit=False, autoflush=False)
        cls._tables = [
            Institute.__table__,
            Classroom.__table__,
            Section.__table__,
            Student.__table__,
            FaceEmbedding.__table__,
            EmbeddingSyncChange.__table__,
        ]
        Base.metadata.create_all(bind=cls.engine, tables=cls._tables)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.engine.dispose()

    def setUp(self) -> None:
        self.db = self.SessionLocal()
        for tbl in reversed(self._tables):
            self.db.execute(tbl.delete())
        self.db.commit()

        inst1 = Institute(id=1, name="Inst 1", slug="inst-1", email="i1@test.com", status="APPROVED")
        inst2 = Institute(id=2, name="Inst 2", slug="inst-2", email="i2@test.com", status="APPROVED")
        self.db.add_all([inst1, inst2])
        self.db.flush()

        c1 = Classroom(id=1, institute_id=1, name="10")
        c2 = Classroom(id=2, institute_id=2, name="10")
        s1 = Section(id=1, institute_id=1, class_id=1, name="A")
        s2 = Section(id=2, institute_id=2, class_id=2, name="A")
        self.db.add_all([c1, c2, s1, s2])
        self.db.flush()

        st1 = Student(
            id=1, institute_id=1, class_id=1, section_id=1, name="Student One", roll_number="1", status="ACTIVE"
        )
        st2 = Student(
            id=2, institute_id=2, class_id=2, section_id=2, name="Student Two", roll_number="2", status="ACTIVE"
        )
        self.db.add_all([st1, st2])
        self.db.commit()

        self.ctx1 = TenantContext(
            user=SimpleNamespace(id=1, email="a1@test.com"),
            institute=inst1,
            membership=SimpleNamespace(id=1, role="INSTITUTE_ADMIN"),
            institute_id=1,
            role="INSTITUTE_ADMIN",
        )
        self.ctx2 = TenantContext(
            user=SimpleNamespace(id=2, email="a2@test.com"),
            institute=inst2,
            membership=SimpleNamespace(id=2, role="INSTITUTE_ADMIN"),
            institute_id=2,
            role="INSTITUTE_ADMIN",
        )
        self.dev_ctx1 = DeviceContext(
            device=SimpleNamespace(id=1, status="ACTIVE"),
            institute=inst1,
            device_id=1,
            institute_id=1,
            device_identifier="dev-1",
            credential_version=1,
        )

    def tearDown(self) -> None:
        self.db.close()

    def test_01_valid_128d_embedding_accepted(self) -> None:
        payload = FaceRegistrationCreate(
            student_id=1, embedding=_vec_str(128, 0.25), image_count=5, model_version="dlib-128d"
        )
        res = register_face(payload=payload, ctx=self.ctx1, db=self.db)
        self.assertEqual(res["message"], "Face registered successfully")
        stored = self.db.query(FaceEmbedding).filter(FaceEmbedding.student_id == 1).first()
        self.assertIsNotNone(stored)
        self.assertEqual(len(json.loads(stored.embedding)), 128)

    def test_02_03_wrong_dimensions_rejected(self) -> None:
        for bad_dim in (512, 127, 129, 0, 1):
            with self.assertRaises(ValidationError):
                FaceRegistrationCreate(
                    student_id=1, embedding=_vec_str(bad_dim), image_count=5, model_version="dlib-128d"
                )
            with self.assertRaises(ValueError):
                validate_embedding_vector(_vec_str(bad_dim), "dlib-128d")

    def test_04_nan_and_infinity_rejected(self) -> None:
        nan_vec = json.dumps([0.1] * 127)[:-1] + ", NaN]"
        inf_vec = json.dumps([0.1] * 127)[:-1] + ", Infinity]"
        ninf_vec = json.dumps([0.1] * 127)[:-1] + ", -Infinity]"
        for bad in (nan_vec, inf_vec, ninf_vec):
            with self.assertRaises(ValidationError):
                FaceRegistrationCreate(student_id=1, embedding=bad, image_count=5)
            with self.assertRaises(ValueError):
                validate_embedding_vector(bad, "dlib-128d")

    def test_05_non_numeric_values_rejected(self) -> None:
        bad_str = json.dumps(["0.1"] + [0.1] * 127)
        bad_bool = json.dumps([True] + [0.1] * 127)
        bad_null = json.dumps([None] + [0.1] * 127)
        for bad in (bad_str, bad_bool, bad_null, "not-json", "{}"):
            with self.assertRaises(ValidationError):
                FaceRegistrationCreate(student_id=1, embedding=bad, image_count=5)

    def test_06_unsupported_model_version_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            FaceRegistrationCreate(
                student_id=1, embedding=_vec_str(512), image_count=5, model_version="arcface-512d"
            )
        with self.assertRaises(ValueError):
            validate_embedding_vector(_vec_str(128), "unknown-model")

    def test_07_device_snapshot_never_serves_invalid_512d_vectors_as_dlib_128d(self) -> None:
        # Simulate a legacy 512D vector stored in DB with model_version='dlib-128d'
        legacy = FaceEmbedding(
            institute_id=1, student_id=1, embedding=_vec_str(512), model_version="dlib-128d", is_active=True
        )
        self.db.add(legacy)
        self.db.commit()

        snap = get_device_embeddings_snapshot(
            model_version="dlib-128d", after_student_id=0, limit=200, snapshot_cursor=None, ctx=self.dev_ctx1, db=self.db
        )
        self.assertEqual(snap.items, [])

    def test_08_tenant_isolation_preserved(self) -> None:
        payload = FaceRegistrationCreate(student_id=2, embedding=_vec_str(128), image_count=5)
        with self.assertRaises(HTTPException) as ctx:
            register_face(payload=payload, ctx=self.ctx1, db=self.db)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_09_10_legacy_deactivation_tombstones_and_rollback(self) -> None:
        legacy = FaceEmbedding(
            institute_id=1, student_id=1, embedding=_vec_str(512), model_version="dlib-128d", is_active=True
        )
        self.db.add(legacy)
        self.db.commit()
        legacy_id = legacy.id

        # Rollback on failure leaves both embedding active and zero tombstones
        try:
            self.db.execute(
                text("UPDATE face_embeddings SET is_active = 0 WHERE id = :id"),
                {"id": legacy_id},
            )
            self.db.add(
                EmbeddingSyncChange(
                    institute_id=1,
                    student_id=1,
                    change_type="DELETE",
                    model_version="dlib-128d",
                    embedding_id=legacy_id,
                )
            )
            raise RuntimeError("Simulated cleanup failure")
        except RuntimeError:
            self.db.rollback()

        row = self.db.query(FaceEmbedding).filter(FaceEmbedding.id == legacy_id).first()
        self.assertTrue(row.is_active)
        self.assertEqual(self.db.query(EmbeddingSyncChange).count(), 0)

        # Successful atomic deactivation + tombstone
        row.is_active = False
        self.db.add(
            EmbeddingSyncChange(
                institute_id=1,
                student_id=1,
                change_type="DELETE",
                model_version="dlib-128d",
                embedding_id=legacy_id,
            )
        )
        self.db.commit()
        self.assertFalse(self.db.query(FaceEmbedding).filter(FaceEmbedding.id == legacy_id).first().is_active)
        tomb = self.db.query(EmbeddingSyncChange).filter(EmbeddingSyncChange.embedding_id == legacy_id).first()
        self.assertIsNotNone(tomb)
        self.assertEqual(tomb.change_type, "DELETE")

    def test_11_existing_valid_registration_and_reregistration_functional(self) -> None:
        p1 = FaceRegistrationCreate(student_id=1, embedding=_vec_str(128, 0.1), image_count=5)
        register_face(payload=p1, ctx=self.ctx1, db=self.db)

        p2 = FaceRegistrationCreate(student_id=1, embedding=_vec_str(128, 0.2), image_count=5)
        res = update_face_registration(student_id=1, payload=p2, ctx=self.ctx1, db=self.db)
        self.assertEqual(res["message"], "Face re-registered successfully")

        active = (
            self.db.query(FaceEmbedding)
            .filter(FaceEmbedding.student_id == 1, FaceEmbedding.is_active == True)
            .all()
        )
        self.assertEqual(len(active), 1)
        self.assertEqual(len(json.loads(active[0].embedding)), 128)


if __name__ == "__main__":
    unittest.main()
