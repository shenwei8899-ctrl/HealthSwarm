"""家庭档案持久化与带身份范围的查询。"""

from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import and_, exists, func, or_, select, text
from yuxi.storage.postgres.models_business import (
    FamilyArchive,
    FamilyAudit,
    FamilyMeasurement,
    FamilyMember,
    FamilyProfileRevision,
    User,
)

_read_only_family_scope: ContextVar[bool] = ContextVar("read_only_family_scope", default=False)


@contextmanager
def read_only_family_scope():
    """在已审计的纯只读入口内跳过家庭排他行锁；显式 lock=True 仍强制加锁。"""
    token = _read_only_family_scope.set(True)
    try:
        yield
    finally:
        _read_only_family_scope.reset(token)


class FamilyRepository:
    """所有操作使用调用方拥有的事务。"""

    def __init__(self, db):
        self.db = db

    def visible_families(self, uid, *, include_inactive=False):
        """仅查询本人已认领的家庭，普通访问要求有效成员关系。"""
        membership = exists().where(FamilyMember.family_id == FamilyArchive.id, FamilyMember.subject_uid == uid)
        if not include_inactive:
            membership = membership.where(FamilyMember.is_active.is_(True))
        return select(FamilyArchive).where(membership, FamilyArchive.archived_at.is_(None))

    async def list_families(self, uid):
        """列出可访问家庭。"""
        return list((await self.db.scalars(self.visible_families(uid).order_by(FamilyArchive.created_at))).all())

    async def get_family(self, fid, uid, *, include_inactive=False, lock=None):
        """按场景决定是否锁定家庭；受控写入默认加排他行锁以与授权撤回串行化。"""
        should_lock = (not _read_only_family_scope.get()) if lock is None else bool(lock)
        query = self.visible_families(uid, include_inactive=include_inactive).where(FamilyArchive.id == fid)
        if should_lock:
            query = query.with_for_update()
        return await self.db.scalar(query)

    async def owned_family(self, uid):
        """读取用户唯一管理的家庭。"""
        return await self.db.scalar(
            select(FamilyArchive).where(FamilyArchive.owner_uid == uid, FamilyArchive.archived_at.is_(None))
        )

    async def lock_membership(self, uid):
        """同一账号的建家、加入与切换串行。"""
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": f"family-membership:{uid}"},
        )

    async def active_membership(self, uid):
        """有效归属由数据库唯一索引保证。"""
        return await self.db.scalar(
            select(FamilyMember).where(FamilyMember.subject_uid == uid, FamilyMember.is_active.is_(True))
        )

    async def lock_families(self, ids):
        """多家庭事务固定按编号加锁。"""
        rows = await self.db.scalars(
            select(FamilyArchive)
            .where(FamilyArchive.id.in_(ids), FamilyArchive.archived_at.is_(None))
            .order_by(FamilyArchive.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return {row.id: row for row in rows}

    async def pending_guardians(self):
        """审核队列只查询有效待审关系。"""
        return (
            await self.db.execute(
                select(FamilyArchive, FamilyMember, User.username)
                .join(FamilyMember, FamilyMember.family_id == FamilyArchive.id)
                .join(User, User.uid == FamilyMember.guardian_uid)
                .where(
                    FamilyArchive.archived_at.is_(None),
                    FamilyMember.guardian_status == "pending",
                    FamilyMember.is_active.is_(True),
                )
            )
        ).all()

    async def guardian_review_context(self, fid, mid):
        """独立审核入口以家庭行锁串行化，不借用家庭管理员权限。"""
        family = (await self.lock_families([fid])).get(fid)
        return family, await self.member(fid, mid) if family else None

    async def members(self, fid):
        """按稳定顺序读取成员。"""
        return list(
            (
                await self.db.scalars(
                    select(FamilyMember)
                    .where(FamilyMember.family_id == fid)
                    .order_by(FamilyMember.updated_at, FamilyMember.id)
                )
            ).all()
        )

    async def member(self, fid, mid):
        """成员 ID 必须属于当前家庭。"""
        return await self.db.scalar(select(FamilyMember).where(FamilyMember.id == mid, FamilyMember.family_id == fid))

    async def invitation(self, code_hash):
        """只查找邀请的归属，调用方随后锁定家庭并重新核对。"""
        return await self.db.scalar(select(FamilyMember).where(FamilyMember.invite_hash == code_hash))

    async def invitation_family(self, fid):
        """签名已校验的邀请按家庭行锁串行接受与认领。"""
        return (await self.lock_families([fid])).get(fid)

    async def inviter_name(self, uid):
        """邀请预览仅读取邀请人的公开称呼。"""
        return await self.db.scalar(select(User.username).where(User.uid == uid))

    async def subject_member(self, fid, uid):
        """防止同一账户在同一家庭认领多个身份。"""
        return await self.db.scalar(
            select(FamilyMember).where(FamilyMember.family_id == fid, FamilyMember.subject_uid == uid)
        )

    async def linked_health_member(self, fid, mid):
        """唯一正式来源关联只用于当前档案事务中的营养结果失效。"""
        from yuxi.storage.postgres.models_health import HealthFamilyProfileLink

        return await self.db.scalar(
            select(HealthFamilyProfileLink.member_id).where(
                HealthFamilyProfileLink.family_id == fid, HealthFamilyProfileLink.source_member_id == mid
            )
        )

    async def linked_health_members(self, fid, member_ids):
        """在当前家庭内批量读取目录成员的健康对象关联。"""
        from yuxi.storage.postgres.models_health import HealthFamilyProfileLink

        if not member_ids:
            return {}
        rows = await self.db.execute(
            select(HealthFamilyProfileLink.source_member_id, HealthFamilyProfileLink.member_id).where(
                HealthFamilyProfileLink.family_id == fid,
                HealthFamilyProfileLink.source_member_id.in_(member_ids),
            )
        )
        return dict(rows.all())

    async def linked_weight_target_member(self, fid, mid, rid):
        """只失效最高专业投影明确选中的体重，不把新实测当作自动替换。"""
        from yuxi.storage.postgres.models_health import HealthProfileSnapshot

        member_id = await self.linked_health_member(fid, mid)
        if member_id is None:
            return None
        projection = await self.db.scalar(
            select(HealthProfileSnapshot)
            .where(HealthProfileSnapshot.member_id == member_id)
            .order_by(HealthProfileSnapshot.version.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        proof = projection.attestation if projection is not None else None
        source = proof.get("weight_measurement_source") if isinstance(proof, dict) else None
        if isinstance(source, dict) and (
            source.get("family_id"),
            source.get("source_member_id"),
            source.get("record_id"),
        ) == (fid, mid, rid):
            return member_id
        return None

    async def measurement_page(
        self,
        mids,
        kinds=None,
        since=None,
        until=None,
        *,
        condition=None,
        include_voided=False,
        limit=100,
        offset=0,
        record_ids=None,
    ):
        """按授权作用域统计和分页，不以截断列表推断总数。"""
        query = self._measurement_query(mids, kinds, since, until, condition, include_voided)
        if record_ids is not None:
            query = query.where(FamilyMeasurement.id.in_(record_ids))
        total = await self.db.scalar(select(func.count()).select_from(query.subquery()))
        rows = await self.db.scalars(
            query.order_by(FamilyMeasurement.measured_at.desc(), FamilyMeasurement.id).offset(offset).limit(limit)
        )
        return list(rows.all()), total

    async def measurement_statistics(self, visible, since, until):
        """数据库内按当前授权成员、指标和上海日期聚合有效记录。"""
        scopes = [
            and_(FamilyMeasurement.member_id == mid, FamilyMeasurement.kind.in_(kinds))
            for mid, kinds in visible.items()
            if kinds
        ]
        if not scopes:
            return []
        day = func.date(func.timezone("Asia/Shanghai", func.timezone("UTC", FamilyMeasurement.measured_at)))
        query = (
            select(FamilyMeasurement.member_id, FamilyMeasurement.kind, day.label("day"), func.count().label("count"))
            .where(
                or_(*scopes),
                FamilyMeasurement.measured_at >= since,
                FamilyMeasurement.measured_at < until,
                FamilyMeasurement.voided_at.is_(None),
            )
            .group_by(FamilyMeasurement.member_id, FamilyMeasurement.kind, day)
        )
        return list((await self.db.execute(query)).all())

    async def measurement_trend(self, mid, kinds, since, until, condition):
        """趋势从全部有效记录选取每日最后实测，与表格分页独立。"""
        records = self._measurement_query([mid], kinds, since, until, condition, False).subquery()
        day = func.date(func.timezone("Asia/Shanghai", func.timezone("UTC", records.c.measured_at)))
        ranked = select(
            records.c.kind,
            records.c["values"],
            records.c.measured_at,
            func.row_number()
            .over(partition_by=(records.c.kind, day), order_by=(records.c.measured_at.desc(), records.c.id.desc()))
            .label("rank"),
        ).subquery()
        rows = await self.db.execute(select(ranked).where(ranked.c.rank == 1).order_by(ranked.c.measured_at))
        return list(rows.all())

    async def actor_names(self, fid):
        """仅使用该家庭成员昵称解释操作者，不公开账户资料。"""
        rows = await self.db.execute(
            select(FamilyMember.subject_uid, FamilyMember.name).where(FamilyMember.family_id == fid)
        )
        return {uid: name for uid, name in rows if uid}

    async def confirmations(self, mid):
        """读取每个档案版本首次本人确认的时间。"""
        rows = await self.db.execute(
            select(FamilyAudit.version, func.min(FamilyAudit.created_at))
            .where(FamilyAudit.member_id == mid, FamilyAudit.action == "profile.confirm")
            .group_by(FamilyAudit.version)
        )
        return dict(rows.all())

    async def measurement(self, rid):
        """读取幂等记录。调用方必须先校验目标成员权限。"""
        return await self.db.scalar(select(FamilyMeasurement).where(FamilyMeasurement.id == rid))

    async def revisions(self, mid, *, limit=20, offset=0):
        """多读取一个相邻快照，用于分页边界的字段差异。"""
        query = select(FamilyProfileRevision).where(FamilyProfileRevision.member_id == mid)
        total = await self.db.scalar(select(func.count()).select_from(query.subquery()))
        records = await self.db.scalars(
            query.order_by(FamilyProfileRevision.version.desc()).offset(offset).limit(limit + 1)
        )
        return list(records.all()), total

    async def audit(self, fid, mid, uid, action, version=None, *, occurred_at=None):
        """记录元信息，不把健康数值写入日志。"""
        metadata = {"created_at": occurred_at} if occurred_at is not None else {}
        self.db.add(
            FamilyAudit(family_id=fid, member_id=mid, actor_uid=uid, action=action, version=version, **metadata)
        )
        await self.db.flush()

    def _measurement_query(self, mids, kinds, since, until, condition, include_voided):
        """分页与计数共用同一过滤语义。"""
        query = select(FamilyMeasurement).where(FamilyMeasurement.member_id.in_(mids))
        if kinds is not None:
            query = query.where(FamilyMeasurement.kind.in_(kinds))
        if since is not None:
            query = query.where(FamilyMeasurement.measured_at >= since)
        if until is not None:
            query = query.where(FamilyMeasurement.measured_at < until)
        if condition is not None:
            query = query.where(FamilyMeasurement.condition == condition)
        if not include_voided:
            query = query.where(FamilyMeasurement.voided_at.is_(None))
        return query
