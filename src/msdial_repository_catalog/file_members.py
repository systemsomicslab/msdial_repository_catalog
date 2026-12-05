"""Metadata-only archive members, file roles and encoding relationships (step 5)."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path

from .classification.report import open_read_only
from .raw_headers import REPOSITORIES, _hash, basename, iter_workspaces, norm
from .unit_identity import canonical_json

TABLES = ('repository_object', 'member', 'file_twin')
SQL = """
CREATE TABLE repository_object(
 object_id TEXT PRIMARY KEY,repository TEXT NOT NULL,accession TEXT NOT NULL,url TEXT NOT NULL,
 sha256 TEXT NOT NULL,name TEXT NOT NULL,size_bytes INTEGER NOT NULL,role TEXT NOT NULL,
 source_path TEXT NOT NULL,source_sha256 TEXT NOT NULL
);
CREATE TABLE member(
 member_id TEXT PRIMARY KEY,object_id TEXT NOT NULL REFERENCES repository_object,
 path TEXT NOT NULL,size_bytes INTEGER NOT NULL,role TEXT NOT NULL,supported INTEGER NOT NULL,
 virtual INTEGER NOT NULL,source_path TEXT NOT NULL,source_sha256 TEXT NOT NULL,details_json TEXT NOT NULL,
 UNIQUE(object_id,path)
);
CREATE INDEX idx_member_object ON member(object_id,path);
CREATE TABLE file_twin(
 twin_id TEXT PRIMARY KEY,left_member_id TEXT NOT NULL REFERENCES member,right_member_id TEXT NOT NULL REFERENCES member,
 status TEXT NOT NULL,evidence_json TEXT NOT NULL
);
"""


def file_role(name):
    """Roles describe metadata, not a promise that a vendor reader is available on this OS."""
    path = norm(name).casefold()
    if '://' in path:
        path=urllib.parse.urlsplit(path).path
    leaf = basename(path)
    for component in path.split('/')[:-1]:
        if component.endswith(('.d', '.raw', '.fid')):
            return 'vendor_internal', False
    if re.search(r'\.wiff(?:2)?\.(?:scan|.*~idx\d+)$', leaf) or leaf.endswith(('.scan','.wiff2.scan')):
        return 'auxiliary', False
    if leaf.endswith('.mzml'):
        return 'converted', True
    if leaf.endswith(('.mzxml','.mzdata','.mzdata.xml')):
        return 'converted_unsupported', False
    if leaf.endswith(('.mdpeak','.mdscan','.mdalign','.mdmsp','.mztab','.mztabm','.mgf','.msp','.csv','.xlsx','.xls')):
        return 'results', False
    if leaf.endswith(('.pdf','.doc','.docx','.ppt','.pptx','.html','.htm','.txt','.md')):
        return 'documentation', False
    if leaf.endswith(('.zip','.tar','.tar.gz','.tgz','.7z','.rar')):
        inner=re.sub(r'\.(?:tar\.gz|zip|tar|tgz|7z|rar)$','',leaf)
        if inner.endswith(('.csv','.xlsx','.xls','.mdpeak','.mdscan','.mdalign','.mztab','.mgf','.msp')):
            return 'results',False
        if inner.endswith(('.pdf','.doc','.docx','.ppt','.pptx','.txt','.md')):
            return 'documentation',False
        words = re.sub(r'[^a-z0-9]+',' ',leaf)
        if re.search(r'\b(?:raw(?:data)?|mzml|mzxml|wiff2?)\b',words):
            return 'archive_unknown',False
        if re.search(r'\b(?:documentation|documents?|readme|protocols?|manual|methods?|resources?|supplements?|reports?|sample metadata|sample info|manifests?)\b',words):
            return 'documentation', False
        if re.search(r'\b(?:results?|processed|annotations?|tables?|figures?|normalized|matrix|quantification)\b',words):
            return 'results', False
        return 'archive_unknown', False
    if leaf.endswith(('.raw','.d','.wiff','.wiff2','.lcd','.qgd','.cdf','.baf','.tdf','.tsf','.fid')):
        return 'raw', True
    return 'unknown', False


def _json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _logical_container(path):
    pieces = norm(path).split('/')
    for i,piece in enumerate(pieces[:-1]):
        if piece.casefold().endswith(('.d','.raw','.fid')):
            return '/'.join(pieces[:i+1])
    return None


def _stem(path):
    value = norm(path).casefold()
    value = re.sub(r'\.(?:mzml|mzxml|mzdata\.xml|raw|wiff2?|lcd|qgd|cdf|d|fid)$','',value)
    return re.sub(r'\.(?:raw|wiff2?|d)$','',value)


def _add_member(connection, object_id, path, size, source_path, source_hash, details=None, virtual=False):
    if path.startswith('/') or '..' in norm(path).split('/') or re.match(r'^[A-Za-z]:',path):
        raise ValueError('Archive members must be safe relative metadata paths')
    role,supported = file_role(path)
    identifier = _hash([object_id,path])
    connection.execute('INSERT OR IGNORE INTO member VALUES(?,?,?,?,?,?,?,?,?,?)',
        (identifier,object_id,path,int(size or 0),role,int(supported),int(virtual),str(source_path),source_hash,canonical_json(details or {})))
    return identifier


def _listing_rows(path):
    with Path(path).open(encoding='utf-8-sig',newline='') as handle:
        yield from csv.DictReader(handle,delimiter='\t')


def collect_members(output, *, analysis_roots=(), header_store=None, workspaces=None, seed_member_store=None, progress=None):
    """Write a NEW combined evidence file, preserving a supplied header store by read-only backup."""
    output = Path(output)
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open('xb'):
        pass
    connection = sqlite3.connect(output)
    connection.row_factory=sqlite3.Row
    stats={'errors':[],'sources_read':0}
    try:
        if header_store and seed_member_store:
            raise ValueError('Use either a header-store seed or a member-store seed')
        if header_store or seed_member_store:
            source=open_read_only(seed_member_store or header_store)
            try:
                source.backup(connection)
            finally:
                source.close()
        if not seed_member_store:
            connection.executescript(SQL)
        for root in (() if seed_member_store else analysis_roots):
            for repository in REPOSITORIES:
                repo=Path(root)/repository
                if not repo.is_dir():
                    continue
                for study in sorted(repo.iterdir()):
                    objects=study/'_dl'/'o'
                    if not objects.is_dir():
                        continue
                    for directory in sorted(objects.iterdir()):
                        entry_path=directory/'entry.json'
                        listing=directory/'members.tsv'
                        if not entry_path.is_file():
                            continue
                        try:
                            data=entry_path.read_bytes()
                            entry=json.loads(data.decode('utf-8-sig'))
                            listing_hash=hashlib.sha256(listing.read_bytes()).hexdigest() if listing.is_file() else ''
                            for url in sorted({str(item.get('url') or '') for item in entry.get('urls') or []} - {''}):
                                object_id=_hash([repository,study.name,url,entry.get('sha256') or ''])
                                role,_=file_role(entry.get('name') or '')
                                connection.execute('INSERT OR IGNORE INTO repository_object VALUES(?,?,?,?,?,?,?,?,?,?)',
                                    (object_id,repository,study.name,url,entry.get('sha256') or '',entry.get('name') or '',
                                     int(entry.get('size_bytes') or 0),role,str(entry_path),hashlib.sha256(data).hexdigest()))
                                containers=Counter()
                                if listing.is_file():
                                    for row in _listing_rows(listing):
                                        path=norm(row.get('path'))
                                        if path.startswith('obj/'):
                                            continue
                                        if path.startswith(('t/','x/')):
                                            path=path[2:]
                                        if not path or '..' in path.split('/') or path.startswith('/'):
                                            raise ValueError('Unsafe archive member path in listing')
                                        size=int(row.get('size') or 0)
                                        _add_member(connection,object_id,path,size,listing,listing_hash,row)
                                        container=_logical_container(path)
                                        if container:
                                            containers[container]+=size
                                    for path,size in containers.items():
                                        _add_member(connection,object_id,path,size,listing,listing_hash,
                                                    {'rule':'directory-container','component_bytes':size},True)
                                if role not in {'archive_unknown','documentation','results'}:
                                    _add_member(connection,object_id,'',entry.get('size_bytes') or 0,
                                                entry_path,hashlib.sha256(data).hexdigest(),{'name':entry.get('name')})
                                    # The object itself has no member path; its role follows its name.
                                    connection.execute('UPDATE member SET role=?,supported=? WHERE object_id=? AND path=?',
                                                       (*file_role(entry.get('name') or ''),object_id,''))
                            stats['sources_read']+=1
                            if progress and stats['sources_read']%50==0:
                                progress(f"Read {stats['sources_read']} retained download-store listings")
                            connection.commit()
                        except (OSError,ValueError,TypeError) as error:
                            stats['errors'].append({'path':str(entry_path),'error':str(error)})
        # Fallback for pre-store downloads: verified retained archive-extraction listings.
        locations=iter_workspaces(analysis_roots)
        if workspaces is not None:
            roots=[Path(root).resolve() for root in analysis_roots]
            if any(not any(Path(w).resolve().is_relative_to(root) for root in roots) for w in workspaces):
                raise ValueError('Workspace index is outside the allowed analysis roots')
            locations=[(Path(w).parent.parent.name,Path(w).parent.name,Path(w)) for w in sorted(set(map(str,workspaces)))]
        for repository,accession,workspace in locations:
            manifest_path=workspace/'provenance'/'run-manifest.json'
            if not manifest_path.is_file():
                continue
            try:
                manifest=_json(manifest_path)
                for extraction in manifest.get('archive_extractions') or []:
                    url=extraction.get('source_url')
                    reference=extraction.get('members_tsv') or {}
                    listing=Path(reference['path']) if reference.get('path') else None
                    if not url or listing is None or not listing.is_file():
                        continue
                    if listing.suffix.casefold()!='.tsv':
                        raise ValueError('Only retained TSV member metadata may be read')
                    data=listing.read_bytes()
                    digest=hashlib.sha256(data).hexdigest()
                    if not reference.get('sha256') or digest!=reference['sha256']:
                        raise ValueError('Archive listing checksum unavailable or mismatched')
                    object_id=_hash([repository,accession,url,extraction.get('archive_sha256') or ''])
                    connection.execute('INSERT OR IGNORE INTO repository_object VALUES(?,?,?,?,?,?,?,?,?,?)',
                        (object_id,repository,accession,url,extraction.get('archive_sha256') or '',
                         extraction.get('archive_name') or '',int(extraction.get('archive_bytes') or 0),'archive_unknown',
                         str(manifest_path),hashlib.sha256(manifest_path.read_bytes()).hexdigest()))
                    for row in _listing_rows(listing):
                        if row.get('type')=='file' and row.get('disposition')=='extracted':
                            _add_member(connection,object_id,norm(row.get('path')),row.get('size') or 0,listing,digest,row)
            except (OSError,ValueError,TypeError) as error:
                stats['errors'].append({'path':str(manifest_path),'error':str(error)})
        for row in connection.execute('SELECT m.member_id,m.path,m.role,m.supported,o.name FROM member m JOIN repository_object o USING(object_id)').fetchall():
            role,supported=file_role(row['path'] or row['name'])
            if (role,int(supported))!=(row['role'],row['supported']):
                connection.execute('UPDATE member SET role=?,supported=? WHERE member_id=?',(role,int(supported),row['member_id']))
        for row in connection.execute('SELECT object_id,name,role FROM repository_object').fetchall():
            role=file_role(row['name'])[0]
            roles={r[0] for r in connection.execute('SELECT DISTINCT role FROM member WHERE object_id=?',(row[0],))}
            inferred=('spectral_archive' if roles & {'raw','converted'} else 'unsupported_spectra_archive'
                  if 'converted_unsupported' in roles else 'results' if roles and roles <= {'results','documentation','auxiliary'}
                  and 'results' in roles else 'documentation' if roles and roles <= {'documentation','auxiliary'} else None)
            if role in {'archive_unknown','documentation','results'} and inferred:
                role=inferred
            if role!=row['role']:
                connection.execute('UPDATE repository_object SET role=? WHERE object_id=?',(role,row[0]))
        connection.execute('DELETE FROM file_twin')
        _find_twins(connection)
        connection.commit()
        for name in ('repository_object','member','file_twin'):
            stats[name]=connection.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0]
        stats['roles']=dict(connection.execute('SELECT role,COUNT(*) FROM member GROUP BY role'))
        return stats
    finally:
        connection.close()


def _find_twins(connection):
    groups=defaultdict(list)
    for row in connection.execute('SELECT m.*,o.repository,o.accession,o.name FROM member m JOIN repository_object o USING(object_id) '
                                  "WHERE m.role IN ('raw','converted','converted_unsupported')"):
        path=row['path'] or row['name']
        groups[(row['repository'],row['accession'],_stem(path))].append(dict(row))
    for group,rows in groups.items():
        raw=[row for row in rows if row['role']=='raw']
        converted=[row for row in rows if row['role'] in {'converted','converted_unsupported'}]
        if len(raw)==1:
            for other in converted:
                connection.execute('INSERT OR IGNORE INTO file_twin VALUES(?,?,?,?,?)',
                    (_hash([raw[0]['member_id'],other['member_id']]),raw[0]['member_id'],other['member_id'],
                     'candidate',canonical_json({'rule':'same-relative-stem','confidence':.7,
                        'note':'Candidate encoding relationship, not proof of identical scans; no automatic byte saving'})))


class MemberStore:
    def __init__(self,path):
        self.connection=open_read_only(path)
        self._studies={}

    def close(self):
        self.connection.close()

    def for_unit(self,repository,accession,unit):
        key=repository,accession
        if key not in self._studies:
            self._studies[key]=[dict(row) for row in self.connection.execute(
                'SELECT m.*,o.url,o.name,o.sha256 FROM member m JOIN repository_object o USING(object_id) '
                'WHERE o.repository=? AND o.accession=?',key)]
        names=scope_names(unit)
        urls={f.get('url') or f.get('download_url') for f in unit.get('files') or []} - {None,''}
        rows=[r for r in self._studies[key] if not urls or r['url'] in urls]
        header=unit.get('raw_header') or {}
        selected={(r['url'],r['sha256'],r['member']) for r in header.get('selected_members') or []}
        by_base=defaultdict(set)
        name_bases={basename(name) for name in names}
        for row in rows:
            by_base[basename(row['path'] or row['name'])].add(row['member_id'])
        return [{**row,'header_selected':(row['url'],row['sha256'],row['path']) in selected} for row in rows
                if (row['url'],row['sha256'],row['path']) in selected or
                (((row['path'] or row['name']) in names or basename(row['path'] or row['name']) in name_bases)
                 and len(by_base[basename(row['path'] or row['name'])])==1)]

    def describe_unit(self,repository,accession,unit):
        objects=defaultdict(list)
        for row in self.connection.execute('SELECT * FROM repository_object WHERE repository=? AND accession=?',
                                           (repository,accession)):
            objects[row['url']].append(dict(row))
        files=[]
        before,after,raw_preferred={},{},{}
        paired_converted=set()
        pairs=[]
        for sample in unit.get('sample_metadata') or []:
            names=list(dict.fromkeys(sample.get('spectral_files') or []))
            raw=[name for name in names if file_role(name)[0]=='raw']
            converted=[name for name in names if file_role(name)[0] in {'converted','converted_unsupported'}]
            if len(raw)==1:
                for name in converted:
                    pairs.append({'raw':raw[0],'converted':name,'sample_id':sample.get('sample_id'),
                                  'status':'declared_assay_row','evidence':sample.get('spectral_file_columns') or [],
                                  'note':'Repository-declared association, not verified scan identity'})
                    paired_converted.add(norm(name))
        for item in unit.get('files') or []:
            path=item.get('name') or item.get('path') or ''
            url=item.get('url') or item.get('download_url') or ''
            role,supported=file_role(path)
            listed=objects.get(url) or []
            known_roles={obj['role'] for obj in listed}
            if role in {'archive_unknown','documentation','results'} and known_roles=={'spectral_archive'}:
                role,supported='spectral_archive',True
            elif role=='archive_unknown' and len(known_roles)==1:
                role=next(iter(known_roles))
            size=max([int(item.get('size_bytes') or 0)]+[int(obj['size_bytes']) for obj in listed])
            evidence={'rule':'retained-member-listing' if listed else 'filename-role',
                      'objects':[{'source_path':obj['source_path'],'sha256':obj['source_sha256']} for obj in listed]}
            files.append({**item,'role':role,'supported':supported,'role_evidence':evidence})
            key=url or norm(path)
            before[key]=max(before.get(key,0),size)
            if role not in {'documentation','results','auxiliary','vendor_internal','converted_unsupported','unsupported_spectra_archive'}:
                after[key]=max(after.get(key,0),size)
                if norm(path) not in paired_converted:
                    raw_preferred[key]=max(raw_preferred.get(key,0),size)
        raw_names=[norm(f.get('name') or f.get('path')) for f in files if f['role']=='raw']
        converted_names=[norm(f.get('name') or f.get('path')) for f in files if f['role'] in {'converted','converted_unsupported'}]
        raw_stems=Counter(basename(_stem(name)) for name in raw_names)
        converted_by_stem=defaultdict(list)
        for name in converted_names:
            converted_by_stem[basename(_stem(name))].append(name)
        candidates=[{'raw':raw,'converted':converted,'status':'candidate','rule':'unique-basename-stem',
                     'note':'Not proof of identical scan data; no automatic byte saving'}
                    for raw in raw_names if raw_stems[basename(_stem(raw))]==1
                    for converted in converted_by_stem[basename(_stem(raw))]]
        unsupported={'documentation','results','auxiliary','vendor_internal','converted_unsupported','unsupported_spectra_archive'}
        dispositions=([{'code':'no_supported_spectral_inputs','scope':'execution',
                        'details':{'roles':sorted({f['role'] for f in files}),
                                   'note':'Metadata references are retained; no mzXML support or raw download is implied'}}]
                      if files and all(f['role'] in unsupported for f in files) else [])
        return {'files':files,'encoding_pairs':pairs,'encoding_candidates':candidates,'file_dispositions':dispositions,
                'multiple_encodings':bool(raw_names and converted_names),
                'download':{'declared':before,'role_filtered':after,'raw_preferred_declared_pairs':raw_preferred,
                            'unknown_sizes':sum(size==0 for size in before.values())}}


def scope_names(unit):
    names={norm(sample.get('raw_file')) for sample in unit.get('sample_metadata') or []}
    names.update(norm(value) for sample in unit.get('sample_metadata') or [] for value in sample.get('spectral_files') or [])
    names.update(norm(file.get('name') or file.get('path')) for file in unit.get('files') or []
                 if file_role(file.get('name') or file.get('path'))[0] in {'raw','converted','converted_unsupported'})
    return names-{''}


def import_members(destination,store):
    destination.executescript(SQL)
    for table in TABLES:
        columns=list(store.connection.execute(f'PRAGMA table_info({table})'))
        destination.executemany(f"INSERT INTO {table} VALUES({','.join('?' for _ in columns)})",
                               store.connection.execute(f'SELECT * FROM {table}'))
    destination.execute('CREATE TABLE unit_member(unit_id TEXT NOT NULL REFERENCES analysis_unit,member_id TEXT NOT NULL REFERENCES member,'
                        'role TEXT NOT NULL,details_json TEXT NOT NULL,PRIMARY KEY(unit_id,member_id))')


def put_unit_members(destination,store,repository,accession,unit_id,unit):
    has_headers=bool(destination.execute("SELECT 1 FROM sqlite_master WHERE name='file_observation'").fetchone())
    for row in store.for_unit(repository,accession,unit):
        observations=[]
        role=row['role']
        header=unit.get('raw_header') or {}
        if (header.get('class_decision_required') or header.get('curated_observations')) and not row.get('header_selected'):
            role='declared_pending'
        if has_headers:
            observations=[dict(r) for r in destination.execute(
                'SELECT observation_id,fields_json FROM file_observation WHERE repository=? AND accession=? '
                'AND object_url=? AND object_sha256=? AND member_path=?',
                (repository,accession,row['url'],row['sha256'],row['path']))]
            modes={json.loads(r['fields_json'])['method'].get('value') for r in observations
                   if float(json.loads(r['fields_json'])['method'].get('confidence') or 0)>=.8}
            if modes=={'FullScan'} and role!='declared_pending':
                role='raw_ms1_only' if role=='raw' else role+'_ms1_only'
        destination.execute('INSERT OR IGNORE INTO unit_member VALUES(?,?,?,?)',
            (unit_id,row['member_id'],role,canonical_json({'rule':'current-unit-member-match',
                'header_observations':[r['observation_id'] for r in observations]})))
