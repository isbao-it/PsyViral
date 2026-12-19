"""数据库声明基类与UTC文本时间；不包含业务查询。"""

from datetime import UTC, datetime

from sqlalchemy import Text
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    """把带时区datetime写为UTC ISO-8601 TEXT，读取返回UTC datetime。"""

    impl = Text
    cache_ok = True

    def process_bind_param(
        self, value: datetime | str | None, dialect: Dialect | None
    ) -> str | None:
        """将调用方时间转为UTC文本，拒绝无法确定时区的输入。

        Args:
            value: 带时区datetime、ISO-8601字符串或NULL。
            dialect: SQLAlchemy传入的方言，不参与时间语义。

        Returns:
            UTC ISO-8601文本或NULL。
        """
        if value is None:
            return None
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("database datetime requires timezone")
        return parsed.astimezone(UTC).isoformat()

    def process_result_value(self, value: str | None, dialect: Dialect | None) -> datetime | None:
        """将数据库UTC文本还原为带时区datetime，NULL保持为空。

        Args:
            value: SQLite返回的ISO-8601文本或NULL。
            dialect: SQLAlchemy传入的方言。

        Returns:
            UTC datetime或NULL。
        """
        return None if value is None else datetime.fromisoformat(value).astimezone(UTC)


class Base(DeclarativeBase):
    """卡02a typed declarative根类；metadata仅收录实际声明的表。"""

    type_annotation_map = {datetime: UTCDateTime(), str: Text()}
