"""Full-table coverage and bounded evidence samples from local research files."""

from collections import Counter
from pathlib import Path

import pandas as pd


MAX_FIELDS = 12
CHUNK_ROWS = 32_768


def date_coverage(values):
    text = values.astype('string').str.strip()
    dates = text.str.extract(r'^(\d{4}-\d{2}-\d{2})(?:$|[ T])', expand=False)
    compact = text.str.fullmatch(r'\d{8}', na=False)
    dates.loc[compact] = (text.str[:4] + '-' + text.str[4:6] + '-' + text.str[6:8]).loc[compact]
    return pd.to_datetime(dates, format='%Y-%m-%d', errors='coerce')


def preview_value(value):
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return None, False
    if type(value) in (bool, int):
        return value, False
    text = str(value)
    return (value if type(value) is float and text not in ('inf', '-inf') else text[:120],
            len(text) > 120)


def summarize_table(path, fields=(), date_field=None, filters=(), sample=0, offset=0):
    path = Path(path)
    if not 0 <= sample <= 5 or offset < 0 or len(fields) > MAX_FIELDS or len(filters) > MAX_FIELDS:
        raise ValueError('最多分析 12 个字段、12 个筛选条件、回显 5 条样例；样例偏移须为非负数')
    if path.suffix.lower() == '.csv':
        options = dict(dtype='string', keep_default_na=False, encoding='utf-8-sig')
        columns = list(pd.read_csv(path, nrows=0, **options).columns)
        parquet = None
    elif path.suffix.lower() == '.parquet':
        from pyarrow.parquet import ParquetFile

        parquet = ParquetFile(path, memory_map=False)
        columns = parquet.schema_arrow.names
    else:
        raise ValueError('表格摘要支持 CSV 和 Parquet')

    profile = list(dict.fromkeys(fields or columns[:MAX_FIELDS]))
    needed = list(dict.fromkeys([*profile, *(name for name, _ in filters),
                                 *([date_field] if date_field else [])]))
    absent = set(needed) - set(columns)
    if absent:
        raise ValueError('表中没有这些字段：' + ', '.join(sorted(absent)))
    if parquet is None:
        chunks = pd.read_csv(path, usecols=needed, chunksize=CHUNK_ROWS, **options)
    else:
        batches = parquet.iter_batches(batch_size=CHUNK_ROWS, columns=needed)
        chunks = (batch.to_pandas(types_mapper=pd.ArrowDtype) for batch in batches)

    total = matched = invalid_dates = 0
    first_date = last_date = None
    missing = Counter(dict.fromkeys(profile, 0))
    samples = []
    for chunk in chunks:
        frame = chunk.reset_index(drop=True)
        frame.index += total+1
        total += len(frame)
        for name, wanted in filters:
            frame = frame.loc[frame[name].astype('string').eq(wanted).fillna(False)]
        for name in profile:
            values = frame[name]
            missing_values = values.isna()
            if parquet is None:
                missing_values |= values.eq('').fillna(False)
            missing[name] += int(missing_values.sum())
        if date_field and len(frame):
            dates = date_coverage(frame[date_field])
            valid = dates.dropna()
            invalid_dates += len(frame)-len(valid)
            if len(valid):
                lo, hi = valid.min().date().isoformat(), valid.max().date().isoformat()
                first_date = min(first_date, lo) if first_date else lo
                last_date = max(last_date, hi) if last_date else hi
        if len(samples) < sample:
            start = max(0, offset-matched)
            preview = frame[profile].iloc[start:start+sample-len(samples)]
            for record, row in zip(preview.index, preview.to_dict(orient='records')):
                values, clipped = {}, []
                for name, value in row.items():
                    values[name], truncated = preview_value(value)
                    if truncated:
                        clipped.append(name)
                samples.append(dict(record=int(record), values=values, clipped=clipped))
        matched += len(frame)

    result = dict(file=str(path), total_rows=total, matched_rows=matched,
                  column_count=len(columns), columns=columns[:30], columns_truncated=len(columns)>30,
                  filters=list(filters), missing=dict(missing))
    if date_field:
        result['date_coverage'] = dict(field=date_field, first=first_date, last=last_date,
                                       unparsed_rows=invalid_dates, valid_rows=matched-invalid_dates)
    if sample:
        result.update(samples=samples, next_offset=offset+len(samples) if offset+len(samples)<matched else None)
    return result
