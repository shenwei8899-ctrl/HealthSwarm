"""家庭档案用例：权限、版本、幂等、事务与统计。"""

import hashlib
import uuid
from datetime import date, datetime, timedelta, UTC
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from yuxi.repositories.family_repository import FamilyRepository
from yuxi.services.family_schemas import (
    METRIC_FIELDS,
    METRIC_UNITS,
    PROFILE_FIELDS,
    REQUIRED_PROFILE_FIELDS,
    MeasurementInput,
)
from yuxi.storage.postgres.models_business import FamilyArchive, FamilyMeasurement, FamilyMember, FamilyProfileRevision
from yuxi.utils.datetime_utils import format_utc_datetime, utc_now_naive

DISPLAY_ZONE = ZoneInfo("Asia/Shanghai")


def guardian_active(member, uid, now=None):
    """独立审核、有效期限和未成年状态共同决定监护权限。"""
    return bool(
        member.is_active
        and member.guardian_uid == uid
        and member.guardian_status == "approved"
        and member.guardian_reviewed_by
        and member.guardian_reviewed_by != uid
        and member.guardian_expires_at
        and member.guardian_expires_at > (now or utc_now_naive())
        and member.guardian_birth_date
        and (member.profile or {}).get("birth_date") == member.guardian_birth_date.isoformat()
        and not is_adult(member)
    )


def is_adult(member):
    """一期按本人填写的出生日期限制成年成员授权；不替代身份核验。"""
    born = (member.profile or {}).get("birth_date")
    if not born:
        return False
    birth_date = date.fromisoformat(born)
    today = datetime.now(DISPLAY_ZONE).date()
    return today.year - birth_date.year - ((today.month, today.day) < (birth_date.month, birth_date.day)) >= 18


def authorized_fields(family, member, uid, now=None, *, write=False, family_sharing=False):
    """普通档案可显式使用已校验家庭身份；AI 来源默认保留独立字段授权。"""
    if not member.is_active:
        return set()
    if family_sharing or member.subject_uid == uid or guardian_active(member, uid, now):
        return PROFILE_FIELDS | METRIC_FIELDS.keys()
    now = now or utc_now_naive()
    if (
        family.owner_uid == uid
        and member.subject_uid
        and is_adult(member)
        and member.grant_purpose == "family_nutrition"
        and member.grant_expires_at
        and member.grant_expires_at > now
    ):
        readable = set(member.grant_fields or [])
        return readable & set(member.grant_edit_fields or []) if write else readable
    return set()


def member_view(family, member, uid):
    """投影已校验家庭身份可见的普通档案，停用档案隐藏健康字段。"""
    allowed = authorized_fields(family, member, uid, family_sharing=True)
    editable = authorized_fields(family, member, uid, write=True, family_sharing=True)
    profile = {key: value for key, value in (member.profile or {}).items() if key in allowed}
    missing = [key for key in REQUIRED_PROFILE_FIELDS if key in allowed and profile.get(key) in (None, "", [])]
    full_profile_access = set(REQUIRED_PROFILE_FIELDS) <= allowed
    return {
        "id": member.id,
        "member_id": member.person_id or member.id,
        "name": member.name,
        "relationship": member.relationship,
        "is_active": member.is_active,
        "relationship_version": member.relationship_version,
        "is_guardian": guardian_active(member, uid),
        "guardian": {
            "status": member.guardian_status,
            "relationship": member.guardian_relationship,
            "version": member.guardian_version,
            "expires_at": format_utc_datetime(member.guardian_expires_at),
            "reviewed_at": format_utc_datetime(member.guardian_reviewed_at),
            "is_applicant": member.guardian_uid == uid,
        },
        "is_self": member.subject_uid == uid,
        "claimed": member.subject_uid is not None or guardian_active(member, uid),
        "profile": profile,
        "stage_managed": bool((member.profile or {}).get("diet_stage_managed")),
        "profile_access": "family_shared" if member.is_active else "unavailable",
        "allowed_fields": sorted(allowed),
        "editable_fields": sorted(editable),
        "version": member.version,
        "confirmed": member.confirmed_version == member.version if full_profile_access else None,
        "missing_fields": missing,
        "ready": full_profile_access and not missing and member.confirmed_version == member.version,
        "readiness_scope": "basic_profile",
        "unknown_fields": sorted(key for key in allowed & PROFILE_FIELDS if profile.get(key) in (None, "")),
        "confirmed_at": format_utc_datetime(member.confirmed_at) if full_profile_access else None,
        "updated_at": format_utc_datetime(member.updated_at),
        "authorization": {
            "fields": sorted(member.grant_fields or []),
            "edit_fields": sorted(member.grant_edit_fields or []),
            "expires_at": format_utc_datetime(
                member.guardian_expires_at if guardian_active(member, uid) else member.grant_expires_at
            ),
            "purpose": "family_nutrition" if guardian_active(member, uid) else member.grant_purpose,
        }
        if member.subject_uid == uid or family.owner_uid == uid or guardian_active(member, uid)
        else None,
    }


def measurement_view(record, names=None):
    """返回带来源、更正版本及固定单位的实测记录。"""
    names = names or {}
    return {
        "id": record.id,
        "member_id": record.member_id,
        "kind": record.kind,
        "values": record.values,
        "measured_at": format_utc_datetime(record.measured_at),
        "unit": METRIC_UNITS[record.kind],
        "source": record.source,
        "condition": record.condition,
        "note": record.note,
        "version": record.version,
        "previous": record.previous or [],
        "created_by": names.get(record.created_by, "家庭成员"),
        "voided_at": format_utc_datetime(record.voided_at),
        "voided_by": names.get(record.voided_by) if record.voided_by else None,
        "void_reason": record.void_reason,
    }


class FamilyService:
    """持有家庭事务，并在每次读取或副作用前执行授权校验。"""

    def __init__(self, db, uid):
        self.db, self.uid = db, str(uid)
        self.repo = FamilyRepository(db)

    async def context(self, fid, mid=None, *, include_inactive=False, lock=None):
        """获取可访问家庭和严格属于该家庭的成员。"""
        family = await self.repo.get_family(fid, self.uid, include_inactive=include_inactive, lock=lock)
        if family is None:
            raise HTTPException(404, "家庭不存在或不可访问")
        actor = await self.repo.subject_member(fid, self.uid)
        if actor is None or not actor.is_active:
            raise HTTPException(404, "家庭不存在或不可访问")
        member = await self.repo.member(fid, mid) if mid else None
        if mid and (member is None or (not member.is_active and not include_inactive)):
            raise HTTPException(404, "成员不存在")
        return family, member

    def require_fields(self, family, member, fields, *, write=False):
        """已校验家庭身份的共享范围必须覆盖此次普通字段读写。"""
        if not set(fields) <= authorized_fields(family, member, self.uid, write=write, family_sharing=True):
            raise HTTPException(403, "请由成员本人授权对应字段")

    def require_version(self, member, expected):
        """拒绝基于旧版本覆盖最新档案。"""
        if member.version != expected:
            raise HTTPException(409, "档案已更新，请重新核对")

    async def list_families(self):
        """列表只包含家庭关系元信息。"""
        families = await self.repo.list_families(self.uid)
        return [{"id": row.id, "name": row.name, "is_owner": row.owner_uid == self.uid} for row in families]

    async def family(self, fid):
        """返回当前字段范围内的档案，记录访问。"""
        family, _ = await self.context(fid)
        members = await self.repo.members(fid)
        transfer = family.pending_owner_transfer
        actor = next(member for member in members if member.subject_uid == self.uid and member.is_active)
        result = {
            "id": fid,
            "name": family.name,
            "settings": family.settings or {},
            "version": family.version,
            "is_owner": family.owner_uid == self.uid,
            "owner_transfer": transfer
            if transfer and (family.owner_uid == self.uid or transfer.get("member_id") == actor.id)
            else None,
            "members": [member_view(family, member, self.uid) for member in members if member.is_active],
            "inactive_members": [member_view(family, member, self.uid) for member in members if not member.is_active]
            if family.owner_uid == self.uid
            else [],
        }
        await self.repo.audit(fid, None, self.uid, "profiles.read")
        await self.db.commit()
        return result

    async def update_family(self, fid, payload):
        """家庭管理员按版本维护名称及共同生活信息。"""
        family, _ = await self.context(fid)
        if family.owner_uid != self.uid:
            raise HTTPException(403, "仅家庭管理员可维护家庭设置")
        if family.version != payload.expected_version:
            raise HTTPException(409, "家庭设置已更新，请重新核对")
        settings = payload.settings.model_dump(mode="json")
        if family.name != payload.name or family.settings != settings:
            family.name, family.settings = payload.name, settings
            family.version += 1
            await self.repo.audit(fid, None, self.uid, "family.update", family.version)
        await self.db.commit()
        return await self.family(fid)

    async def request_guardian(self, fid, mid, payload):
        """成年家庭成员申请监护，申请本身不开放任何健康字段。"""
        family, member = await self.context(fid, mid)
        applicant = await self.repo.subject_member(fid, self.uid)
        if not applicant or not applicant.is_active or not is_adult(applicant):
            raise HTTPException(403, "请先认领并填写成年本人档案")
        if member.subject_uid == self.uid or member.guardian_status in {"pending", "approved"}:
            raise HTTPException(409, "当前成员已有待审核或有效监护关系，请先撤销")
        if member.guardian_version != payload.expected_version:
            raise HTTPException(409, "监护申请已更新")
        born = (member.profile or {}).get("birth_date")
        if (member.subject_uid and not born) or (born and (born != payload.birth_date.isoformat() or is_adult(member))):
            raise HTTPException(422, "成员已有出生日期须与申请一致；已认领成员须由本人先填写")
        member.guardian_uid, member.guardian_status = self.uid, "pending"
        member.guardian_relationship, member.guardian_birth_date = payload.relationship, payload.birth_date
        member.guardian_expires_at = payload.expires_at.astimezone(UTC).replace(tzinfo=None)
        member.guardian_reviewed_by, member.guardian_reviewed_at = None, None
        member.guardian_version += 1
        await self.repo.audit(fid, mid, self.uid, "guardian.request", member.guardian_version)
        result = member_view(family, member, self.uid)
        await self.db.commit()
        return result

    async def guardian_requests(self):
        """独立管理员只读取审核所需身份元信息，不返回健康档案。"""
        rows = await self.repo.pending_guardians()
        return [
            {
                "family_id": family.id,
                "family_name": family.name,
                "member_id": member.id,
                "member_name": member.name,
                "applicant_uid": member.guardian_uid,
                "applicant_name": applicant_name,
                "relationship": member.guardian_relationship,
                "birth_date": member.guardian_birth_date.isoformat(),
                "version": member.guardian_version,
                "expires_at": format_utc_datetime(member.guardian_expires_at),
                "can_review": member.guardian_uid != self.uid,
            }
            for family, member, applicant_name in rows
        ]

    async def review_guardian(self, fid, mid, payload):
        """独立审核者核对监护资料后批准；禁止申请人自审。"""
        family, member = await self.repo.guardian_review_context(fid, mid)
        if not family or not member or not member.is_active:
            raise HTTPException(404, "监护申请不存在")
        if member.guardian_uid == self.uid:
            raise HTTPException(403, "不能审核自己的监护申请")
        if member.guardian_status != "pending" or member.guardian_version != payload.expected_version:
            raise HTTPException(409, "申请已变更或已处理")
        if payload.approved:
            if not member.guardian_expires_at or member.guardian_expires_at <= utc_now_naive():
                raise HTTPException(409, "监护申请已过期")
            today = datetime.now(DISPLAY_ZONE).date()
            birth = member.guardian_birth_date
            if not birth or today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day)) >= 18:
                raise HTTPException(409, "成员已成年，请重新核对授权")
            applicant = await self.repo.subject_member(fid, member.guardian_uid)
            if not applicant or not applicant.is_active or not is_adult(applicant):
                raise HTTPException(409, "申请人的成年成员关系已失效")
            born = (member.profile or {}).get("birth_date")
            if born and (born != member.guardian_birth_date.isoformat() or is_adult(member)):
                raise HTTPException(409, "成员身份资料已变化，请重新申请")
            if not born:
                if member.subject_uid:
                    raise HTTPException(409, "已认领成员须先补充本人出生日期")
                member.profile = {**(member.profile or {}), "birth_date": member.guardian_birth_date.isoformat()}
                member.version += 1
                member.confirmed_at = None
                self.db.add(
                    FamilyProfileRevision(
                        member_id=mid, version=member.version, profile=member.profile, actor_uid=self.uid
                    )
                )
        member.guardian_status = "approved" if payload.approved else "rejected"
        member.guardian_reviewed_by, member.guardian_reviewed_at = self.uid, utc_now_naive()
        member.guardian_version += 1
        await self.repo.audit(fid, mid, self.uid, "guardian.review", member.guardian_version)
        await self.db.commit()
        return {"status": member.guardian_status, "version": member.guardian_version}

    async def revoke_guardian(self, fid, mid, expected_version):
        """申请人或儿童本人撤销监护，重新申请需重新独立审核。"""
        family, member = await self.context(fid, mid)
        if self.uid not in {member.guardian_uid, member.subject_uid}:
            raise HTTPException(403, "仅申请人或成员本人可撤销监护关系")
        if member.guardian_version != expected_version:
            raise HTTPException(409, "监护关系已更新")
        member.guardian_status = "revoked"
        member.guardian_version += 1
        await self.repo.audit(fid, mid, self.uid, "guardian.revoke", member.guardian_version)
        result = member_view(family, member, self.uid)
        await self.db.commit()
        return result

    async def create_family(self, name, username):
        """每个用户管理一个家庭；重复相同请求返回已有家庭。"""
        await self.repo.lock_membership(self.uid)
        existing = await self.repo.owned_family(self.uid)
        if existing:
            if existing.name != name:
                raise HTTPException(409, "当前账户已经管理一个家庭")
            return await self.family(existing.id)
        if await self.repo.active_membership(self.uid):
            raise HTTPException(409, "当前账号已经属于一个家庭")
        family = FamilyArchive(id=str(uuid.uuid4()), owner_uid=self.uid, name=name)
        member_id = str(uuid.uuid4())
        member = FamilyMember(
            id=member_id, person_id=member_id, family_id=family.id,
            subject_uid=self.uid, name=username, relationship="本人"
        )
        try:
            self.db.add(family)
            await self.db.flush()
            self.db.add(member)
            await self.repo.audit(family.id, member.id, self.uid, "family.create")
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            existing = await self.repo.owned_family(self.uid)
            if existing and existing.name == name:
                return await self.family(existing.id)
            raise HTTPException(409, "当前账户已经管理一个家庭") from None
        return await self.family(family.id)

    async def add_member(self, fid, name, relationship):
        """仅管理员新增成员关系；有效家庭账号共享普通档案。"""
        family, _ = await self.context(fid)
        if family.owner_uid != self.uid:
            raise HTTPException(403, "仅家庭管理员可添加成员")
        members = await self.repo.members(fid)
        if sum(member.is_active for member in members) >= 30:
            raise HTTPException(422, "一个家庭最多30名成员")
        member = FamilyMember(id=str(uuid.uuid4()), family_id=fid, name=name, relationship=relationship)
        self.db.add(member)
        await self.db.flush()
        from yuxi.services.miniapp_report_service import ensure_member_reports

        await ensure_member_reports(self, family, member)
        result = member_view(family, member, self.uid)
        await self.repo.audit(fid, member.id, self.uid, "member.create")
        await self.db.commit()
        return result

    async def update_member(self, fid, mid, payload):
        """有效家庭成员按关系版本维护昵称与关系。"""
        family, member = await self.context(fid, mid)
        if member.relationship_version != payload.expected_version:
            raise HTTPException(409, "成员关系已更新，请重新核对")
        if (member.name, member.relationship) != (payload.name, payload.relationship):
            member.name, member.relationship = payload.name, payload.relationship
            member.relationship_version += 1
            await self.repo.audit(fid, mid, self.uid, "member.update", member.relationship_version)
        result = member_view(family, member, self.uid)
        await self.db.commit()
        return result

    async def member_status(self, fid, mid, payload):
        """退出或停用撤销授权与邀请；恢复共享关系不恢复独立来源授权。"""
        family, member = await self.context(fid, mid, include_inactive=True)
        is_owner = family.owner_uid == self.uid
        if not is_owner and (member.subject_uid != self.uid or payload.is_active):
            raise HTTPException(403, "仅管理员可恢复成员，本人可退出自己的关系")
        if member.subject_uid == family.owner_uid:
            raise HTTPException(409, "家庭管理员不能停用或退出本人关系")
        if member.relationship_version != payload.expected_version:
            raise HTTPException(409, "成员关系已更新，请重新核对")
        if member.is_active != payload.is_active:
            if payload.is_active and sum(row.is_active for row in await self.repo.members(fid)) >= 30:
                raise HTTPException(422, "一个家庭最多30名有效成员")
            if payload.is_active and member.subject_uid and await self.repo.active_membership(member.subject_uid):
                raise HTTPException(409, "该账号已加入其他家庭")
            action = "member.restore" if payload.is_active else "member.deactivate" if is_owner else "member.leave"
            previous_diners = (family.settings or {}).get("default_diners", [])
            await self.set_membership_status(family, member, payload.is_active, action)
            if action == "member.deactivate":
                from yuxi.services.meal_roster_service import schedule_default_roster

                await schedule_default_roster(self.db, self.uid, family, previous_diners, removed_member_id=mid)
        tasks = self.db.info.pop("meal_roster_tasks", [])
        result = member_view(family, member, self.uid)
        try:
            await self.db.commit()
        except IntegrityError as error:
            await self.db.rollback()
            if "uq_active_family_subject" not in str(error.orig):
                raise
            raise HTTPException(409, "该账号已加入其他家庭") from None
        if tasks:
            from yuxi.services.task_service import tasker

            for task in tasks:
                await tasker.publish(task)
        return result

    async def set_membership_status(self, family, member, active, action):
        """退出及切换共用同一撤权路径，由调用方提交。"""
        member.is_active = active
        member.relationship_version += 1
        member.grant_fields, member.grant_edit_fields = [], []
        member.grant_expires_at, member.grant_purpose = None, None
        member.guardian_status = "revoked" if member.guardian_uid else None
        member.guardian_version += 1
        member.invite_hash, member.invite_expires_at = None, None
        await self.repo.audit(family.id, member.id, self.uid, action, member.relationship_version)
        if active:
            return
        for ward in await self.repo.members(family.id):
            if (
                member.subject_uid
                and ward.guardian_uid == member.subject_uid
                and ward.guardian_status in {"pending", "approved"}
            ):
                ward.guardian_status = "revoked"
                ward.guardian_version += 1
                await self.repo.audit(family.id, ward.id, self.uid, "guardian.revoke", ward.guardian_version)
        settings = family.settings or {}
        diners = settings.get("default_diners") or []
        if member.id in diners:
            family.settings = {**settings, "default_diners": [item for item in diners if item != member.id]}
            family.version += 1
        health_member_id = await self.repo.linked_health_member(family.id, member.id)
        if health_member_id is not None:
            from yuxi.repositories.health_quality_repository import HealthQualityRepository

            await HealthQualityRepository(self.db).invalidate(
                member_id=health_member_id, reason="family_profile_source_unavailable"
            )

    async def revoke_invitation(self, fid, mid, code=None):
        """管理员撤销未认领邀请，下次生成不同代码。"""
        family, member = await self.context(fid, mid)
        if family.owner_uid != self.uid or member.subject_uid:
            raise HTTPException(403, "当前成员不能撤销邀请")
        if code and member.invite_hash and member.invite_hash != hashlib.sha256(code.encode()).hexdigest():
            raise HTTPException(409, "邀请已变化，请重新读取后再操作")
        member.invite_hash, member.invite_expires_at = None, None
        await self.repo.audit(fid, mid, self.uid, "member.invite.revoke")
        await self.db.commit()
        return {"revoked": True}

    async def invite(self, fid, mid):
        """只向管理员返回一次性短期邀请；数据库保存摘要。"""
        family, member = await self.context(fid, mid)
        if family.owner_uid != self.uid or member.subject_uid:
            raise HTTPException(403, "当前成员不能重新邀请")
        from yuxi.services.family_invitation_service import prepare_member_invitation

        ticket = prepare_member_invitation(member)
        await self.repo.audit(fid, mid, self.uid, "member.invite")
        await self.db.commit()
        return ticket

    async def authorization(self, fid, mid, fields, purpose, expires_at, edit_fields):
        """本人授予或撤回管理员的独立来源字段权限，不改变普通档案共享。"""
        family, member = await self.context(fid, mid)
        if member.subject_uid != self.uid:
            raise HTTPException(403, "授权须由成员本人确认")
        if fields and not is_adult(member):
            raise HTTPException(422, "请先在本人档案填写出生日期；一期仅支持成年成员向管理员授权")
        if not set(edit_fields) <= set(fields):
            raise HTTPException(422, "代维护范围必须包含在查看范围内")
        member.grant_fields = sorted(set(fields))
        member.grant_edit_fields = sorted(set(edit_fields))
        member.grant_purpose = purpose
        member.grant_expires_at = expires_at.astimezone(UTC).replace(tzinfo=None)
        result = member_view(family, member, self.uid)
        await self.repo.audit(fid, mid, self.uid, "authorization.change")
        await self.db.commit()
        return result

    async def update_profile(self, fid, mid, payload):
        """有效家庭账号按当前版本修改，保存新的完整快照。"""
        family, member = await self.context(fid, mid)
        changes = {
            key: value
            for key, value in payload.profile.model_dump(mode="json").items()
            if key in payload.profile.model_fields_set
        }
        if not changes:
            raise HTTPException(422, "没有档案变更")
        self.require_fields(family, member, changes, write=True)
        self.require_version(member, payload.expected_version)
        changes = {key: value for key, value in changes.items() if (member.profile or {}).get(key) != value}
        if not changes:
            result = member_view(family, member, self.uid)
            await self.db.commit()
            return result
        merged_profile = {**(member.profile or {}), **changes}
        from yuxi.services.diet_stage_guard import require_stage_goal_entry

        require_stage_goal_entry(member.profile or {}, merged_profile)
        from yuxi.services.miniapp_profile_types import miniapp_profile_complete, saved_miniapp_member

        if miniapp_profile_complete(member):
            try:
                saved_miniapp_member(member, merged_profile)
            except ValidationError:
                raise HTTPException(422, "请完整填写性别、出生日期、身高、体重及必填饮食健康资料") from None
        member.profile = merged_profile
        if "birth_date" in changes and member.guardian_status in {"pending", "approved"}:
            member.guardian_status = "revoked"
            member.guardian_version += 1
            await self.repo.audit(fid, mid, self.uid, "guardian.revoke", member.guardian_version)
        if "birth_date" in changes and member.subject_uid and not is_adult(member):
            for ward in await self.repo.members(fid):
                if ward.guardian_uid == member.subject_uid and ward.guardian_status in {"pending", "approved"}:
                    ward.guardian_status = "revoked"
                    ward.guardian_version += 1
                    await self.repo.audit(fid, ward.id, self.uid, "guardian.revoke", ward.guardian_version)
        member.version += 1
        member.confirmed_at = None
        member.updated_at = utc_now_naive()
        self.db.add(
            FamilyProfileRevision(member_id=mid, version=member.version, profile=member.profile, actor_uid=self.uid)
        )
        result = member_view(family, member, self.uid)
        await self.repo.audit(fid, mid, self.uid, "profile.update", member.version)
        health_member_id = await self.repo.linked_health_member(fid, mid)
        if health_member_id is not None:
            from yuxi.repositories.health_quality_repository import HealthQualityRepository

            # 当前事务已经持有家庭锁；只写失效状态，不反向获取健康成员锁。
            await HealthQualityRepository(self.db).invalidate(
                member_id=health_member_id, reason="family_profile_changed"
            )
        await self.db.commit()
        return result

    async def confirm(self, fid, mid, expected_version):
        """本人或有效监护人核对当前档案，管理员身份不授予确认权限。"""
        family, member = await self.context(fid, mid)
        if member.subject_uid != self.uid and not guardian_active(member, self.uid):
            raise HTTPException(403, "档案确认须由本人或有效监护人完成")
        self.require_version(member, expected_version)
        if member.subject_uid == self.uid:
            member.invitation_review_pending = False
        if member.confirmed_version != member.version:
            member.confirmed_version = member.version
            member.confirmed_at = utc_now_naive()
            await self.repo.audit(
                fid, mid, self.uid, "profile.confirm", member.version, occurred_at=member.confirmed_at
            )
        result = member_view(family, member, self.uid)
        await self.db.commit()
        return result

    async def history(self, fid, mid, *, limit=20, offset=0):
        """历史快照使用当前家庭共享范围，退出和停用仍拒绝读取。"""
        family, member = await self.context(fid, mid)
        allowed = authorized_fields(family, member, self.uid, family_sharing=True) & PROFILE_FIELDS
        if not allowed:
            raise HTTPException(403, "无档案访问权限")
        records, total = await self.repo.revisions(mid, limit=limit, offset=offset)
        names = await self.repo.actor_names(fid)
        confirmations = await self.repo.confirmations(mid)
        items = []
        for index, row in enumerate(records[:limit]):
            previous = records[index + 1].profile if index + 1 < len(records) else {}
            changes = {
                key: {"before": previous.get(key), "after": row.profile.get(key)}
                for key in allowed
                if previous.get(key) != row.profile.get(key)
            }
            items.append(
                {
                    "version": row.version,
                    "profile": {k: v for k, v in row.profile.items() if k in allowed},
                    "changes": changes,
                    "actor": names.get(row.actor_uid, "家庭成员"),
                    "created_at": format_utc_datetime(row.created_at),
                    "confirmed_at": format_utc_datetime(confirmations.get(row.version)),
                }
            )
        result = {"items": items, "total": total, "limit": limit, "offset": offset}
        await self.repo.audit(fid, mid, self.uid, "profile.history")
        await self.db.commit()
        return result

    async def measurements(
        self,
        fid,
        mid,
        kind=None,
        days=30,
        *,
        limit=100,
        offset=0,
        condition=None,
        include_voided=False,
        from_date=None,
        to_date=None,
    ):
        """分页读取当前授权指标，支持日期、条件与作废记录筛选。"""
        family, member = await self.context(fid, mid)
        allowed = authorized_fields(family, member, self.uid, family_sharing=True) & METRIC_FIELDS.keys()
        if not allowed or (kind and kind not in allowed):
            raise HTTPException(403, "无指标访问权限")
        since, until = self._measurement_period(days, from_date, to_date)
        records, total = await self.repo.measurement_page(
            [mid],
            [kind] if kind else allowed,
            since,
            until,
            limit=limit,
            offset=offset,
            condition=condition,
            include_voided=include_voided,
        )
        names = await self.repo.actor_names(fid)
        trend = await self.repo.measurement_trend(mid, [kind] if kind else allowed, since, until, condition)
        result = {
            "items": [measurement_view(row, names) for row in records],
            "total": total,
            "limit": limit,
            "offset": offset,
            "truncated": offset + len(records) < total,
            "trend": [
                {"kind": row.kind, "values": row.values, "measured_at": format_utc_datetime(row.measured_at)}
                for row in trend
            ],
        }
        await self.repo.audit(fid, mid, self.uid, "measurements.read")
        await self.db.commit()
        return result

    async def export_measurements(self, fid, mid, kind=None, days=30, **filters):
        """重新校验授权后导出所选记录，超过明确上限时要求缩短范围。"""
        result = await self.measurements(fid, mid, kind, days, limit=10000, **filters)
        if result["truncated"]:
            raise HTTPException(
                422, detail={"code": "export_too_large", "message": "记录超过10000条，请缩短导出日期范围"}
            )
        return {"exported_at": format_utc_datetime(utc_now_naive()), "items": result["items"], "total": result["total"]}

    async def add_measurement(self, fid, mid, payload):
        """幂等创建实测记录，不把失败或重试当成新增摄入。"""
        family, member = await self.context(fid, mid)
        self.require_fields(family, member, [payload.kind], write=True)
        intent = payload.model_dump(mode="json")
        rid = str(payload.id)
        existing = await self.repo.measurement(rid)
        if existing:
            if existing.member_id != mid or existing.created_by != self.uid or existing.creation_intent != intent:
                raise HTTPException(409, "记录ID已经用于其他请求")
            return measurement_view(existing)
        record = FamilyMeasurement(
            id=rid,
            member_id=mid,
            kind=payload.kind,
            values=payload.values,
            measured_at=payload.measured_at.astimezone(UTC).replace(tzinfo=None),
            source=payload.source,
            condition=payload.condition,
            note=payload.note,
            created_by=self.uid,
            creation_intent=intent,
        )
        try:
            self.db.add(record)
            await self.db.flush()
            await self.repo.audit(fid, mid, self.uid, "measurement.create", 1)
            result = measurement_view(record)
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            raise HTTPException(409, "记录ID已经用于其他请求") from None
        return result

    async def correct_measurement(self, fid, mid, rid, payload):
        """更正测量数值及元信息，保留旧快照和操作者。"""
        family, member = await self.context(fid, mid)
        record = await self.repo.measurement(rid)
        if record is None or record.member_id != mid:
            raise HTTPException(404, "记录不存在")
        self.require_fields(family, member, [record.kind], write=True)
        if record.voided_at:
            raise HTTPException(409, "作废记录不能更正，请重新录入正确记录")
        if record.version != payload.expected_version:
            raise HTTPException(409, "记录已更新")
        try:
            updated = MeasurementInput(
                **{
                    "id": record.id,
                    "kind": record.kind,
                    "values": record.values,
                    "measured_at": record.measured_at.replace(tzinfo=UTC),
                    "source": record.source,
                    "condition": record.condition,
                    "note": record.note,
                    **payload.model_dump(exclude_unset=True, exclude={"expected_version"}),
                }
            )
        except ValidationError:
            raise HTTPException(422, "更正信息必须包含有效数值、非未来时间和正确测量条件") from None
        measured_at = updated.measured_at.astimezone(UTC).replace(tzinfo=None)
        names = await self.repo.actor_names(fid)
        if (record.values, record.note, record.measured_at, record.source, record.condition) == (
            updated.values,
            updated.note,
            measured_at,
            updated.source,
            updated.condition,
        ):
            result = measurement_view(record, names)
            await self.db.commit()
            return result
        record.previous = [*(record.previous or []), self._measurement_revision(record, names, "corrected")]
        record.values, record.note = updated.values, updated.note
        record.measured_at = measured_at
        record.source, record.condition = updated.source, updated.condition
        record.version += 1
        record.updated_at = utc_now_naive()
        result = measurement_view(record, names)
        await self.repo.audit(fid, mid, self.uid, "measurement.correct", record.version)
        if record.kind == "weight":
            await self._invalidate_weight_target(fid, mid, rid, "weight_measurement_changed")
        await self.db.commit()
        return result

    async def void_measurement(self, fid, mid, rid, payload):
        """作废保留原值与创建意图，重复同一请求不新增版本。"""
        family, member = await self.context(fid, mid)
        record = await self.repo.measurement(rid)
        if record is None or record.member_id != mid:
            raise HTTPException(404, "记录不存在")
        self.require_fields(family, member, [record.kind], write=True)
        names = await self.repo.actor_names(fid)
        if record.voided_at:
            if (
                record.voided_by != self.uid
                or record.void_reason != payload.reason
                or payload.expected_version not in {record.version, record.version - 1}
            ):
                raise HTTPException(409, "记录已作废，请重新核对")
        else:
            if record.version != payload.expected_version:
                raise HTTPException(409, "记录已更新")
            record.previous = [*(record.previous or []), self._measurement_revision(record, names, "voided")]
            record.voided_at, record.voided_by, record.void_reason = utc_now_naive(), self.uid, payload.reason
            record.version += 1
            record.updated_at = record.voided_at
            await self.repo.audit(fid, mid, self.uid, "measurement.void", record.version)
            if record.kind == "weight":
                await self._invalidate_weight_target(fid, mid, rid, "weight_measurement_changed")
        result = measurement_view(record, names)
        await self.db.commit()
        return result

    async def statistics(self, fid, days=30):
        """仅汇总当前可见实测记录，不计算跨成员的医学平均值。"""
        family, _ = await self.context(fid)
        members = [member for member in await self.repo.members(fid) if member.is_active]
        today = datetime.now(DISPLAY_ZONE).date()
        start = today - timedelta(days=days - 1)
        since = datetime.combine(start, datetime.min.time(), DISPLAY_ZONE).astimezone(UTC).replace(tzinfo=None)
        until = (
            datetime.combine(today + timedelta(days=1), datetime.min.time(), DISPLAY_ZONE)
            .astimezone(UTC)
            .replace(tzinfo=None)
        )
        visible = {row.id: authorized_fields(family, row, self.uid, family_sharing=True) for row in members}
        records = await self.repo.measurement_statistics(
            {mid: fields & METRIC_FIELDS.keys() for mid, fields in visible.items()}, since, until
        )
        dates = {(start + timedelta(days=index)).isoformat(): 0 for index in range(days)}
        counts = {kind: 0 for kind in METRIC_FIELDS}
        for row in records:
            dates[row.day.isoformat()] += row.count
            counts[row.kind] += row.count
        result = {
            "member_count": len(members),
            "visible_member_count": sum(bool(fields) for fields in visible.values()),
            "ready_member_count": sum(member_view(family, row, self.uid)["ready"] for row in members),
            "record_count": sum(row.count for row in records),
            "record_member_count": len({row.member_id for row in records}),
            "daily_counts": [{"date": key, "count": value} for key, value in dates.items()],
            "metric_counts": counts,
            "from": start.isoformat(),
            "to": today.isoformat(),
            "as_of": format_utc_datetime(utc_now_naive()),
            "timezone": "Asia/Shanghai",
        }
        tasks = []
        now = utc_now_naive()
        for row in members:
            view = member_view(family, row, self.uid)

            def task(code, label, tab="profiles"):
                tasks.append({"member_id": row.id, "member_name": row.name, "code": code, "label": label, "tab": tab})

            if not view["allowed_fields"]:
                task("access_pending", "认领、授权或申请监护", "authorization")
                continue
            if view["missing_fields"]:
                task("profile_incomplete", "补充基础资料")
            elif view["confirmed"] is False:
                task("profile_unconfirmed", "确认当前档案")
            if view["unknown_fields"]:
                task("facts_unknown", "核对尚未填写的健康资料")
            expiry = row.guardian_expires_at if view["is_guardian"] else row.grant_expires_at
            if expiry and now < expiry <= now + timedelta(days=7):
                task("access_expiring", "授权将在7天内到期", "authorization")
            allowed_metrics = visible[row.id] & METRIC_FIELDS.keys()
            if allowed_metrics:
                recent, _ = await self.repo.measurement_page([row.id], allowed_metrics, limit=1)
                if not recent:
                    task("measurements_missing", "添加首条健康指标", "metrics")
                elif recent[0].measured_at < now - timedelta(days=30):
                    task("measurements_old", "已有30天未更新健康指标", "metrics")
            today_text = today.isoformat()
            for goal in view["profile"].get("health_goals") or []:
                if goal.get("status") == "active" and goal.get("review_date") and goal["review_date"] <= today_text:
                    task("goal_review", "复盘到期的行为目标")
                    break
            for medication in view["profile"].get("medication_records") or []:
                if medication.get("status") == "current" and (
                    not medication.get("dose") or not medication.get("frequency")
                ):
                    task("medication_incomplete", "核对用药剂量与频次")
                    break
        result["tasks"] = tasks
        result["readiness_scope"] = "basic_profile"
        await self.repo.audit(fid, None, self.uid, "statistics.read")
        await self.db.commit()
        return result

    async def _invalidate_weight_target(self, fid, mid, rid, reason):
        """当前家庭写事务只收敛绑定该记录的营养流程，不反向锁健康成员。"""
        health_member_id = await self.repo.linked_weight_target_member(fid, mid, rid)
        if health_member_id is not None:
            from yuxi.repositories.health_quality_repository import HealthQualityRepository

            await HealthQualityRepository(self.db).invalidate(member_id=health_member_id, reason=reason)

    def _measurement_revision(self, record, names, action):
        """在受控记录内保存完整旧状态，审计表仍只保存元信息。"""
        return {
            "version": record.version,
            "values": record.values,
            "note": record.note,
            "measured_at": format_utc_datetime(record.measured_at),
            "source": record.source,
            "condition": record.condition,
            "action": action,
            "actor": names.get(self.uid, "家庭成员"),
            "corrected_at": format_utc_datetime(utc_now_naive()),
        }

    def _measurement_period(self, days, from_date, to_date):
        """把上海自然日范围转换为统一 UTC 查询边界。"""
        today = datetime.now(DISPLAY_ZONE).date()
        end = to_date or today
        start = from_date or end - timedelta(days=days - 1)
        if start > end or end > today or (end - start).days >= 366:
            raise HTTPException(
                422, detail={"code": "invalid_period", "message": "日期范围须为过去或今天，且不超过366天"}
            )
        since = datetime.combine(start, datetime.min.time(), DISPLAY_ZONE).astimezone(UTC).replace(tzinfo=None)
        until = (
            datetime.combine(end + timedelta(days=1), datetime.min.time(), DISPLAY_ZONE)
            .astimezone(UTC)
            .replace(tzinfo=None)
        )
        return since, until
