#!/usr/bin/env python3
"""Read-only offline delivery audit. Writes only reports/cache under --output.

No mounts, installation, service actions or network sources are used. APT uses
an isolated config/status/cache and simulation; its local file index is prepared
with `update` inside that isolated tree, never /var/lib/apt.
"""
import argparse
import datetime
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import time
import threading

_LIB_DIR = Path(__file__).resolve().parent
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))
import assets_path  # noqa: E402

NODE = ['socat', 'conntrack', 'ipset', 'ebtables', 'ipvsadm', 'tar', 'iptables', 'nfs-common', 'chrony']
ALL = NODE + ['nfs-kernel-server', 'python3']


def detect_host_os_key(root, os_release_path='/etc/os-release'):
    path = Path(os_release_path)
    if not path.is_file():
        return ''
    fields = {}
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            fields[k.strip()] = v.strip().strip('"').strip("'")
    mod_path = Path(root) / 'lib' / 'os-deps.py'
    if mod_path.is_file():
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location('rise_os_deps', str(mod_path))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.detect_os(fields.get('ID', ''), fields.get('VERSION_ID', ''), fields.get('VERSION', ''), legacy=False)
        except Exception:
            pass
    ident = fields.get('ID', '').lower()
    ver = fields.get('VERSION_ID', '').lower()
    if ident == 'ubuntu' and ver in ('22.04', '24.04', '20.04', '18.04'):
        return 'ubuntu' + ver.replace('.', '')
    return ''


def normalize_arch(machine):
    value = (machine or '').lower()
    if value in ('x86_64', 'amd64'):
        return 'amd64'
    if value in ('aarch64', 'arm64'):
        return 'arm64'
    raise ValueError('不支持的架构: ' + str(machine))


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(4*1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def relative(name):
    name = name.removeprefix('./') if hasattr(str, 'removeprefix') else (name[2:] if name.startswith('./') else name)
    p = PurePosixPath(name)
    if p.is_absolute() or '..' in p.parts or not name or '\\' in name:
        raise ValueError('unsafe archive/index path: ' + name)
    return name


def target_under(base, name):
    target = base/relative(name)
    try: target.resolve().relative_to(base.resolve())
    except ValueError: raise ValueError('cache path escapes output directory: '+name)
    return target


def deb822(text):
    result = []; record = {}; key = None
    for line in text.splitlines() + ['']:
        if not line:
            if record: result.append(record)
            record = {}; key = None
        elif line[0].isspace() and key:
            record[key] += '\n' + line
        elif ':' in line:
            key, value = line.split(':', 1); record[key] = value.strip()
    return result


def run(args, logfile, env=None, timeout=90, stdout=None):
    with Path(logfile).open('wb') as log:
        p = subprocess.run(args, stdout=stdout or log, stderr=log,
                           env=env, timeout=timeout, check=False)
    return p.returncode


def extract_tar(source, dest, select=lambda name: True):
    index = []
    with tarfile.open(source, 'r|gz') as archive:
        for member in archive:
            if member.isdir(): continue
            name = relative(member.name)
            if not member.isfile(): raise ValueError('archive has link/special file: '+name)
            index.append({'name': name, 'size': member.size})
            if select(name):
                target = target_under(dest, name); target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('wb') as out:
                    shutil.copyfileobj(archive.extractfile(member), out)
    return index


class Audit:
    def __init__(self, root, out, version, arch='amd64'):
        self.root, self.out, self.version = root, out, version
        self.arch = normalize_arch(arch)
        self.cache = out/'cache'; self.cache.mkdir(parents=True, exist_ok=True)
        self.checks = []; self.start = time.monotonic()
        self.stage='准备检测'
        self.data = {'schema':1, 'root':str(root), 'kubernetes':version, 'architecture':self.arch,
                     'generated_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),
                     'evidence_inputs':{'media':[]},
                     'network_used':False, 'installed_anything':False, 'mounted_anything':False,
                     'checks':self.checks, 'limitations':[
                         'APT simulation does not run package maintainer scripts, start services or prove reboot/runtime compatibility.',
                         'Empty dpkg status tests package closure; it is stricter than a supported fresh Ubuntu base OS.',
                         'OCI descriptor presence and manifest hashes are checked; no actual registry push or CRI pull is performed.']}

    def progress(self, number, message):
        self.stage=message
        print('[离线预检 %s/7] %s（%.1fs）' % (number, message, time.monotonic()-self.start), file=sys.stderr, flush=True)

    def fingerprint(self, path, sha256=None):
        st=path.stat()
        return dict(path=str(path.resolve()),size=st.st_size,mtime_ns=st.st_mtime_ns,
                    sha256=sha256 or digest(path))

    def track_source(self, path, sha256=None):
        try: path.resolve().relative_to(self.root)
        except ValueError:return
        entry=self.fingerprint(path,sha256)
        if not any(e['path']==entry['path'] for e in self.data['evidence_inputs']['media']):
            self.data['evidence_inputs']['media'].append(entry)

    def add(self, code, status, detail, severity='blocker', **extra):
        self.checks.append(dict(code=code, status=status, detail=detail, severity=severity, **extra))
        if status != 'passed': print('[%s] %s: %s' % (status.upper(), code, detail), file=sys.stderr, flush=True)

    def checksums(self, manifest, base, optional=()):
        results = []
        self.track_source(manifest)
        # Entries may carry a third column (for example the KubeKey version in
        # lib/kk-binaries.sha256). One file can only match one recorded build, so
        # group by name and accept a match against any recorded entry; comment
        # lines and blank lines are not checks.
        entries = {}
        for line in manifest.read_text().splitlines():
            text = line.strip()
            if not text or text.startswith('#'): continue
            parts = text.split()
            if len(parts) < 2: continue
            expected, name = parts[0], relative(parts[1].lstrip('*'))
            version = parts[2] if len(parts) > 2 else ''
            entries.setdefault(name, []).append((expected, version))
        for name, candidates in entries.items():
            file = base/name
            actual = digest(file) if file.is_file() else None
            if actual is not None:self.track_source(file,actual)
            matched = [version for expected, version in candidates if actual == expected]
            passed = bool(matched)
            expected = candidates[0][0] if len(candidates) == 1 else '|'.join(item[0] for item in candidates)
            if passed and len(candidates) > 1:
                detail = 'SHA256 matched recorded ' + (', '.join(matched) or 'entry')
            else:
                detail = 'SHA256 matched' if passed else ('file missing' if actual is None else 'SHA256 mismatch')
            severity = 'warning' if name in optional else 'blocker'
            self.add('sha256:'+name, 'passed' if passed else 'failed', detail, severity,
                     path=str(file), expected=expected, actual=actual,
                     versions=[version for _expected, version in candidates])
            results.append({'name':name, 'expected':expected, 'actual':actual, 'passed':passed})
        return results

    def package_repo(self, repo):
        index = repo/'Packages'
        if not index.exists():
            index.write_bytes(gzip.decompress((repo/'Packages.gz').read_bytes()))
        packages = deb822(index.read_text())
        failures = []
        for pkg in packages:
            filename = relative(pkg['Filename']); file = target_under(repo, filename)
            if not file.is_file(): failures.append(pkg['Package']+':missing:'+filename); continue
            expected = pkg.get('SHA256', '')
            if not re.fullmatch('[0-9a-f]{64}', expected): failures.append(pkg['Package']+':missing_sha256'); continue
            if file.stat().st_size != int(pkg['Size']) or digest(file) != expected:
                failures.append(pkg['Package']+':size_or_sha256_mismatch')
                continue
            if shutil.which('dpkg-deb'):
                fields=('Package','Version','Architecture','Depends','Pre-Depends')
                control=subprocess.check_output(['dpkg-deb','-f',str(file),*fields],text=True)
                actual=deb822(control)[0]
                if any(' '.join(actual.get(k,'').split())!=' '.join(pkg.get(k,'').split()) for k in fields):
                    failures.append(pkg['Package']+':control_metadata_mismatch')
        self.add('package_files:'+repo.name, 'failed' if failures else 'passed',
                 failures or '%d package files match index sizes and SHA256' % len(packages), repository=str(repo))
        return packages

    def apt_simulate(self, label, repos, targets, installed=True):
        work=self.out/('apt-'+label); work.mkdir(exist_ok=True)
        for name in ('lists/partial','archives/partial','log','empty'): (work/name).mkdir(parents=True,exist_ok=True)
        status=work/'status'
        if installed: shutil.copyfile(self.cache/'host-dpkg-status',status)
        else: status.write_text('')
        sources=work/'sources.list'
        sources.write_text(''.join('deb [trusted=yes] file:%s ./\n' % p for p in repos))
        config=work/'apt.conf'
        config.write_text('''Dir::Etc::main "/dev/null";
Dir::Etc::parts "%s";
Dir::Etc::sourcelist "%s";
Dir::Etc::sourceparts "%s";
Dir::Etc::preferences "/dev/null";
Dir::Etc::preferencesparts "%s";
Dir::State "%s";
Dir::State::status "%s";
Dir::State::lists "%s";
Dir::State::extended_states "%s";
Dir::Cache "%s";
Dir::Cache::archives "%s";
Dir::Cache::pkgcache "";
Dir::Cache::srcpkgcache "";
Dir::Log "%s";
APT::Architecture "%s";
APT::Architectures { "%s"; };
Acquire::Languages "none";
Acquire::AllowInsecureRepositories "true";
Debug::NoLocking "true";
''' % (work/'empty', sources, work/'empty',work/'empty', work, status, work/'lists',work/'extended_states',work,work/'archives',work/'log',self.arch,self.arch))
        env=dict(os.environ,APT_CONFIG=str(config),LC_ALL='C')
        # Default hooks and network source directories are disabled in APT_CONFIG.
        rc=run(['apt-get','update'],work/'update.log',env=env)
        if rc:
            self.add('apt:'+label,'unknown','isolated local index failed: '+(work/'update.log').read_text(errors='replace')[-6000:],log=str(work/'update.log'))
            return {'status':'unknown','exit_code':rc,'targets':targets}
        rc=run(['apt-get','--simulate','--no-install-recommends','install',*targets],work/'simulate.log',env=env)
        output=(work/'simulate.log').read_text(errors='replace')
        removals=[line for line in output.splitlines() if line.startswith('Remv ')]
        if removals:
            self.add('apt_removals:'+label,'warning',removals,'warning')
        status_name='passed' if rc==0 else 'failed'
        self.add('apt:'+label,status_name,'dependency solver succeeded' if rc==0 else output[-6000:],
                 'blocker' if installed else 'warning',log=str(work/'simulate.log'),removals=removals)
        return {'status':status_name,'exit_code':rc,'targets':targets,'log':str(work/'simulate.log'),
                'would_remove':removals,'would_install':[line for line in output.splitlines() if line.startswith('Inst ')]}

    def execute(self):
        self.data['evidence_inputs']['dpkg_status']=self.fingerprint(Path('/var/lib/dpkg/status'))
        shutil.copyfile('/var/lib/dpkg/status',self.cache/'host-dpkg-status')
        if digest(self.cache/'host-dpkg-status')!=self.data['evidence_inputs']['dpkg_status']['sha256']:
            raise ValueError('system dpkg state changed during snapshot; retry audit')
        for path in (Path(__file__).resolve(),self.root/'lib/artifact-requirements.sh'):
            self.track_source(path)
        self.progress(1,'校验 KubeKey 离线镜像与制品摘要')
        art_root = assets_path.artifact_dir(self.root)
        deps_root = assets_path.deps_dir(self.root)
        other_arch = 'arm64' if self.arch == 'amd64' else 'amd64'
        optional_tools = (
            'tools/amd64/oras_1.3.0_linux_amd64.tar.gz',
            'tools/arm64/oras_1.3.0_linux_arm64.tar.gz',
            f'tools/{other_arch}/nerdctl-2.2.1-linux-{other_arch}.tar.gz',
        )
        results=self.checksums(art_root/'SHA256SUMS',art_root,optional_tools)
        art_dir = art_root/'kubekey'
        dir_mode = art_dir.is_dir() and (art_dir/'SHA256SUMS').is_file()
        if dir_mode:
            archive=next((x for x in results if x['name']=='kubekey/SHA256SUMS'), None)
            if archive is None:
                self.add('artifact_manifest', 'failed', 'artifact/SHA256SUMS 缺少 kubekey/SHA256SUMS')
                return
            self.data['artifact_mode']='directory'
        else:
            archive=next((x for x in results if x['name']=='kubekey-artifact.tgz'), None)
            if archive is None:
                self.add('artifact_manifest', 'failed', 'artifact/SHA256SUMS 缺少 kubekey-artifact.tgz')
                return
            self.data['artifact_mode']='archive'
        self.data['artifact_sha256']=archive['actual']
        self.data['artifact_manifest_complete']=all(x['passed'] for x in results)
        if not archive['passed']: return
        if dir_mode:
            self.progress(2,'校验离线制品目录清单与成员摘要（免解压）')
            dir_results=self.checksums(art_dir/'SHA256SUMS', art_dir)
            names={item['name'] for item in dir_results}
            self.data['archive_member_count']=len(dir_results)
            art_base=art_dir
        else:
            self.progress(2,'读取归档成员清单')
            binding=self.cache/'source-sha256'
            index_path=self.cache/'archive-index.json'
            # The cache is trusted only if all extracted files match its saved hashes.
            files_path=self.cache/'extracted-sha256.json'
            valid=False
            if binding.exists() and index_path.exists() and files_path.exists() and binding.read_text()==archive['actual']:
                saved=json.loads(files_path.read_text())
                valid=all(target_under(self.cache,n).is_file() and digest(target_under(self.cache,n))==h for n,h in saved.items())
            if valid: index=json.loads(index_path.read_text())
            else:
                index=extract_tar(art_root/'kubekey-artifact.tgz',self.cache,
                                  lambda n:n=='manifests.yaml' or '/manifests/' in n)
                index_path.write_text(json.dumps(index,indent=2))
                saved={str(p.relative_to(self.cache)):digest(p) for p in self.cache.rglob('*') if p.is_file()
                       and (str(p.relative_to(self.cache))=='manifests.yaml' or '/manifests/' in str(p.relative_to(self.cache)))}
                files_path.write_text(json.dumps(saved,indent=2));binding.write_text(archive['actual'])
            names={v['name'] for v in index};self.data['archive_member_count']=len(index)
            art_base=self.cache
        use_deps_bundle = deps_root.is_dir()
        script='''ROOT="$1"; KUBE_VERSION="$2"; NODE_ARCH="$3"; COMPONENTS=all; LOCAL_STORAGE=true; NFS_MODE=new; NFS_CSI_ENABLED=true
has_role() { [ "$1" = registry ]; }
. "$ROOT/lib/artifact-requirements.sh"
artifact_required_members
'''
        required=subprocess.check_output(['bash','-c',script,'audit',str(self.root),self.version,self.arch],text=True).splitlines()
        missing=sorted(set(required)-names)
        self.add('selected_artifact_members','failed' if missing else 'passed',missing or '%d selected binary/chart paths present' % len(required))
        self.data['required_members']=required
        repo = None
        packages = []
        if use_deps_bundle:
            self.progress(3,'检查 %s 精简系统依赖包（%s）' % (deps_root, self.arch))
            arch_bundles=[p for p in sorted(deps_root.glob(f'k8s-depends_*_{self.arch}.tgz'))]
            if not arch_bundles:
                self.add('deps_bundle_architecture','failed','deps 目录中没有 %s 架构的 k8s-depends_*.tgz 依赖包' % self.arch)
                return
            self.data['deps_bundles']=[p.name for p in arch_bundles]
            self.add('deps_bundle:'+self.arch,'passed','%d %s bundle archives available' % (len(arch_bundles), self.arch))
            host_os_key = detect_host_os_key(self.root)
            deb_candidates = []
            if host_os_key:
                deb_candidates.append(deps_root/f'k8s-depends_{host_os_key}_{self.arch}.tgz')
            deb_bundle = next((p for p in deb_candidates if p.is_file()), None)
            if deb_bundle and shutil.which('dpkg-deb') and (host_os_key.startswith('ubuntu') or host_os_key.startswith('debian') or host_os_key.startswith('uos')):
                repo=self.cache/'bundle-repo'; repo.mkdir(exist_ok=True)
                extract_tar(deb_bundle, repo)
                debs=sorted(repo.rglob('*.deb'))
                if debs:
                    pkg_records=[]
                    for deb in debs:
                        rel_deb=deb.relative_to(repo).as_posix()
                        ctrl=subprocess.check_output(['dpkg-deb','-f',str(deb)],text=True)
                        pkg_records.append(ctrl.rstrip()+'\n'+f'Filename: ./{rel_deb}\nSize: {deb.stat().st_size}\nSHA256: {digest(deb)}\n')
                    (repo/'Packages').write_text('\n'.join(pkg_records),encoding='utf-8')
                    packages=self.package_repo(repo)
        else:
            self.add('deps_bundle','failed','未找到系统依赖包目录: %s' % deps_root)
            return
        self.progress(4,'核对本机基础软件包状态')
        self.data['package_catalog']={'iso':[{k:p.get(k,'') for k in ('Package','Version','Architecture','Depends','Pre-Depends')} for p in packages]}
        available={p['Package'] for p in packages}
        query=subprocess.run(['dpkg-query','-W','-f=${Package}\t${Version}\t${Status}\n',*sorted(set(ALL))],capture_output=True,text=True)
        installed={line.split('\t')[0]:line.split('\t')[1] for line in query.stdout.splitlines() if line.endswith('install ok installed')}
        self.data['packages']=[{'package':p,'on_media':p in available,'installed_version':installed.get(p)} for p in sorted(set(ALL))]
        if repo is not None:
            for p in sorted(set(ALL)-available):
                self.add('package_on_media:'+p,'failed','package absent from bundle repository; host installed='+str(installed.get(p)),
                         'warning' if p in installed else 'blocker')
        self.progress(5,'隔离 APT 模拟当前本机依赖解析（仅 file: 源）')
        if repo is None or not shutil.which('apt-get'):
            self.add('apt_solver','unknown','当前控制端未匹配到对应的 APT .deb bundle 或缺少 apt-get；跳过本机模拟',
                     'warning' if use_deps_bundle else 'blocker')
            self.data['simulations']={'node-base':{'status':'skipped'},'node-nfs':{'status':'skipped'}}
        else:
            self.data['simulations']={}
            for label, repos, targets in [('node-base',[repo],NODE),('node-nfs',[repo],NODE+['nfs-kernel-server'])]:
                self.progress(5,'本机模拟 '+label)
                self.data['simulations'][label]=self.apt_simulate(label,repos,targets)
            self.progress(6,'空 dpkg 状态解析，检验介质自身的包依赖闭包')
            self.data['simulations']['empty-state']=self.apt_simulate('empty-state',[repo],ALL,installed=False)
            self.data['simulations']['empty-state-present-packages']=self.apt_simulate(
                'empty-state-present-packages',[repo],[p for p in ALL if p in available],installed=False)
        self.progress(7,'检查 OCI manifests 引用与摘要')
        missing_refs=[];bad=[];checked=0
        for file in (art_base/'images').rglob('sha256:*'):
            if '/manifests/' not in str(file):continue
            if 'sha256:'+digest(file)!=file.name:bad.append(str(file.relative_to(art_base)))
            data=json.loads(file.read_text());checked+=1
            for descriptor in data.get('manifests',[])+data.get('layers',[])+([data['config']] if 'config' in data else []):
                value=descriptor.get('digest','')
                prefix=str(file.parent.relative_to(art_base))
                if prefix+'/'+value not in names and 'images/blobs/'+value not in names:missing_refs.append(value)
        self.add('oci_manifest_sha256','failed' if bad else 'passed',bad or '%d manifests match digest filenames' % checked)
        self.add('oci_descriptor_presence','failed' if missing_refs else 'passed',sorted(set(missing_refs)) or 'all manifest/config/layer references present')

    def save(self):
        initial=self.data['evidence_inputs'].get('dpkg_status')
        if initial and digest(Path(initial['path']))!=initial['sha256']:
            self.add('dpkg_state_changed','unknown','system package state changed during audit; repeat before installation')
        self.data['blockers']=[c for c in self.checks if c['status'] in ('failed','unknown') and c['severity']=='blocker']
        self.data['warnings']=[c for c in self.checks if c['status']!='passed' and c['severity']=='warning']
        self.data['status']='blocked' if self.data['blockers'] else 'checked_with_limits'
        self.data['elapsed_seconds']=round(time.monotonic()-self.start,2)
        (self.out/'report.json').write_text(json.dumps(self.data,ensure_ascii=False,indent=2)+'\n')
        print('[离线预检完成] %s；阻塞 %d 项；报告 %s' % (self.data['status'],len(self.data['blockers']),self.out/'report.json'),file=sys.stderr)
        return 2 if self.data['blockers'] else 0


def kubernetes_versions(root):
    found=[]
    for path in sorted((Path(root) / 'configs').glob('v*.yaml')):
        if not re.fullmatch(r'v\d+\.\d+\.\d+', path.stem):
            continue
        body=path.read_text(encoding='utf-8')
        match=re.search(r'^\s*kube_version:\s*["\']?(v\d+\.\d+\.\d+)', body, re.MULTILINE)
        if not match or match.group(1) != path.stem:
            raise ValueError('版本文件与 kube_version 不一致: '+path.name)
        found.append(path.stem)
    if not found:
        raise ValueError('configs/ 下没有可用的 Kubernetes 版本文件')
    return sorted(set(found), key=lambda value: tuple(int(x) for x in re.findall(r'\d+', value)), reverse=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--kubernetes')
    parser.add_argument('--arch')
    args=parser.parse_args()
    try:
        versions=kubernetes_versions(args.root)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.kubernetes is None:
        args.kubernetes=versions[0]
    elif args.kubernetes not in versions:
        parser.error('invalid Kubernetes version: '+args.kubernetes)
    os.umask(0o077)
    try:args.output.mkdir(parents=True,exist_ok=False)
    except OSError as error:parser.error('output must be a new directory: '+str(error))
    try:
        arch=normalize_arch(args.arch or __import__('platform').machine())
    except ValueError as error:
        parser.error(str(error))
    audit=Audit(args.root.resolve(),args.output.resolve(),args.kubernetes,arch)
    stop=threading.Event()
    def heartbeat():
        while not stop.wait(10):
            print('[离线预检进行中] %s；累计 %.1fs' % (audit.stage,time.monotonic()-audit.start),file=sys.stderr,flush=True)
    worker=threading.Thread(target=heartbeat,daemon=True);worker.start()
    try:
        audit.execute()
    except (OSError,ValueError,KeyError,tarfile.TarError,subprocess.SubprocessError) as error:
        audit.add('audit_error','unknown',str(error));audit.save();return 1
    finally:
        stop.set();worker.join(timeout=1)
    return audit.save()


if __name__=='__main__':sys.exit(main())
