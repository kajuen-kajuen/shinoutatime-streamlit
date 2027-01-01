"""
データモデル v2 の TSV リポジトリ

data/v2/ の5つのテーブルを、スキーマ(src/models/schema.py)に沿って読み書きします。
保存するときは毎回、決まった順(docs/specs/data-model.md「並び順」)に並べ直します。
保存は、5つを一時ファイルに書いてから置き換えます。
"""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

from src.exceptions.errors import DataLoadError, DataSaveError
from src.models.schema import ALL_SCHEMAS, TableSchema

logger = logging.getLogger(__name__)

# 保存の途中の一時ファイルの名前の末尾(<テーブル>.tsv.tmp)
TEMPORARY_SUFFIX = ".tmp"


@dataclass
class Dataset:
    """5つのテーブル(すべての値は文字列。空は "")"""
    tables: Dict[str, pd.DataFrame] = field(default_factory=dict)

    def __getitem__(self, name: str) -> pd.DataFrame:
        return self.tables[name]

    def __setitem__(self, name: str, df: pd.DataFrame) -> None:
        self.tables[name] = df

    @classmethod
    def empty(cls) -> "Dataset":
        return cls({s.name: pd.DataFrame(columns=list(s.columns), dtype=str) for s in ALL_SCHEMAS})


def _id_number(value: str) -> int:
    """'a0012' や 's0003' の数字の部分"""
    digits = value[1:]
    return int(digits) if digits.isdigit() else 0


def sort_table(name: str, df: pd.DataFrame, dataset: Dataset) -> pd.DataFrame:
    """テーブルを決まった順に並べる"""
    if df.empty:
        return df.reset_index(drop=True)
    if name == "contents":
        keys = df.assign(_has_time=df["start_time"] != "")
        keys = keys.sort_values(["date", "_has_time", "start_time", "content_id"], kind="mergesort")
        return keys.drop(columns="_has_time").reset_index(drop=True)
    if name == "performances":
        order = {cid: i for i, cid in enumerate(sort_table("contents", dataset["contents"], dataset)["content_id"])}
        keyed = df.assign(
            _content=df["content_id"].map(order).fillna(len(order)),
            _seq=pd.to_numeric(df["seq"], errors="coerce").fillna(0),
        )
        keyed = keyed.sort_values(["_content", "content_id", "_seq"], kind="mergesort")
        return keyed.drop(columns=["_content", "_seq"]).reset_index(drop=True)
    if name in ("artists", "songs"):
        id_col = "artist_id" if name == "artists" else "song_id"
        keyed = df.assign(_n=df[id_col].map(_id_number))
        return keyed.sort_values(["_n", id_col], kind="mergesort").drop(columns="_n").reset_index(drop=True)
    if name == "aliases":
        keyed = df.assign(_n=df["song_id"].map(_id_number))
        keyed = keyed.sort_values(["_n", "raw_title", "raw_artist"], kind="mergesort")
        return keyed.drop(columns="_n").reset_index(drop=True)
    return df.reset_index(drop=True)


def _write_tsv(path: Path, df: pd.DataFrame) -> None:
    """1テーブルを TSV に書く(UTF-8、LF、タブ区切り)"""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        df.to_csv(f, sep="\t", index=False, lineterminator="\n")


class TableRepository:
    """data/v2/ のようなディレクトリの5テーブルを読み書きする"""

    def __init__(self, directory: str):
        self.directory = Path(directory)

    def path(self, schema: TableSchema) -> Path:
        return self.directory / schema.filename

    def load_table(self, schema: TableSchema) -> pd.DataFrame:
        """1テーブルを読む。ファイルが無ければ空のテーブル"""
        path = self.path(schema)
        if not path.exists():
            return pd.DataFrame(columns=list(schema.columns), dtype=str)
        try:
            df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, encoding="utf-8")
        except Exception as e:
            raise DataLoadError(file_path=str(path), message=f"TSV を読めません: {e}")
        missing = [c for c in schema.columns if c not in df.columns]
        essential = [c for c in missing if c in schema.required or c in schema.primary_key]
        if essential:
            raise DataLoadError(file_path=str(path), message=f"列が足りません: {essential}")
        for column in missing:
            # 後から足した任意の列は、古いファイルでは空として読む(次の保存で列が加わる)
            logger.info("%s に列 %s が無いので空として読みます", path, column)
            df[column] = ""
        extra = [c for c in df.columns if c not in schema.columns]
        if extra:
            raise DataLoadError(file_path=str(path), message=f"知らない列があります: {extra}")
        return df[list(schema.columns)]

    def load(self) -> Dataset:
        """5テーブルをまとめて読む"""
        return Dataset({s.name: self.load_table(s) for s in ALL_SCHEMAS})

    def _temporary_path(self, schema: TableSchema) -> Path:
        return self.directory / (schema.filename + TEMPORARY_SUFFIX)

    def save(self, dataset: Dataset) -> None:
        """5テーブルを、決まった順に並べ直して保存する(UTF-8、LF、タブ区切り)

        5つを一時ファイル(<テーブル>.tsv.tmp)に書き終えてから置き換える。途中で失敗したら
        元のファイルは保存の前のまま(置き換え済みのものは元に戻す)で、DataSaveError を投げる。
        """
        # 1. 準備: ファイルに触れる前に、5つを整えて並べ直す
        prepared: List[Tuple[TableSchema, pd.DataFrame]] = []
        for schema in ALL_SCHEMAS:
            # 無かった列は数値(NaN)の列になる。pandas は数値の列を "" で埋められなくなるので、先に object にする
            df = dataset[schema.name].reindex(columns=list(schema.columns)).astype(object).fillna("").astype(str)
            prepared.append((schema, sort_table(schema.name, df, dataset)))
        try:
            originals = self._write_temporaries(prepared)  # 2. 書く
            self._replace_all(originals)  # 3. 置き換える
        finally:
            self._remove_temporaries()
        for schema, df in prepared:
            logger.info("保存しました: %s (%d 行)", self.path(schema), len(df))

    def _write_temporaries(self, prepared: List[Tuple[TableSchema, pd.DataFrame]]) -> Dict[str, Optional[bytes]]:
        """5つを一時ファイルに書き、元の中身(無ければ None)を返す。失敗は DataSaveError"""
        path = self.directory
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            for schema, df in prepared:
                path = self.path(schema)
                _write_tsv(self._temporary_path(schema), df)
            originals: Dict[str, Optional[bytes]] = {}
            for schema, _ in prepared:
                path = self.path(schema)
                originals[schema.name] = path.read_bytes() if path.exists() else None
        except OSError as e:
            raise DataSaveError(file_path=str(path), message=f"{e}(5つのテーブルは変えていません)") from e
        return originals

    def _replace_all(self, originals: Dict[str, Optional[bytes]]) -> None:
        """一時ファイルを本来の名前に置き換える。途中で失敗したら、置き換え済みを元に戻す"""
        replaced: List[TableSchema] = []
        for schema in ALL_SCHEMAS:
            path = self.path(schema)
            try:
                os.replace(self._temporary_path(schema), path)
            except OSError as e:
                failed = self._restore(replaced, originals)
                if failed:
                    message = (
                        f"{e}(元に戻せなかったテーブルがあります: {', '.join(failed)}。"
                        "これらは新しい内容、残りは保存の前のままです)"
                    )
                else:
                    message = f"{e}(置き換えの途中で失敗したので元に戻しました。5つのテーブルは保存の前のままです)"
                raise DataSaveError(file_path=str(path), message=message) from e
            replaced.append(schema)

    def _restore(self, replaced: List[TableSchema], originals: Dict[str, Optional[bytes]]) -> List[str]:
        """置き換え済みのテーブルを元の中身に戻す。戻せなかったファイル名(ALL_SCHEMAS の順)を返す"""
        failed: List[str] = []
        for schema in reversed(replaced):
            path = self.path(schema)
            temporary = self._temporary_path(schema)
            original = originals[schema.name]
            try:
                if original is None:
                    # 保存の前に無かったファイルは消す
                    path.unlink(missing_ok=True)
                else:
                    # 元の中身を一時ファイルに書いてから置き換える(戻す途中でも半端なファイルを作らない)
                    temporary.write_bytes(original)
                    os.replace(temporary, path)
            except OSError as e:
                logger.error("元に戻せませんでした: %s: %s", path, e)
                failed.append(schema.filename)
        return failed[::-1]

    def _remove_temporaries(self) -> None:
        """残った一時ファイルを消す(例外は出さない)"""
        if not self.directory.is_dir():
            return
        for schema in ALL_SCHEMAS:
            temporary = self._temporary_path(schema)
            try:
                temporary.unlink(missing_ok=True)
            except OSError as e:
                logger.warning("一時ファイルを消せませんでした: %s: %s", temporary, e)
