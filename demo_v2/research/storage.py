"""Linux mount identity fence. Only called by the research disk worker.

The underlying (unmounted) mountpoint must also be root-owned, empty and
non-writable by the service. This OS permission boundary prevents SQLite WAL
creation in a fallback directory during a check/unmount race. No mounts or disk
configuration are performed here.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import re
from uuid import UUID


@dataclass(frozen=True)
class VolumeIdentity:
    mountpoint: Path
    fsid: int
    volume_id: str
    filesystem: str = 'ext4'

    def __post_init__(self):
        if not self.mountpoint.is_absolute() or self.fsid<0 or self.filesystem!='ext4':
            raise ValueError('Expected private ext4 mount identity')
        UUID(self.volume_id)

    @classmethod
    def from_env(cls, env):
        keys=['DEMO_RESEARCH_MOUNT','DEMO_RESEARCH_FSID','DEMO_RESEARCH_VOLUME_ID']
        if not all(env.get(key) for key in keys):
            return None
        return cls(Path(env[keys[0]]),int(env[keys[1]]),env[keys[2]])


def unescape(value):
    return re.sub(r'\\([0-7]{3})',lambda match:chr(int(match[1],8)),value)


class StorageFence:
    def __init__(self, config, *, mountinfo=Path('/proc/self/mountinfo'),stat=os.stat,statvfs=os.statvfs):
        self.config,self.mountinfo,self.stat,self.statvfs=config,Path(mountinfo),stat,statvfs
        self.mount_id=None

    def check(self):
        identity=self.config.volume
        if not self.config.require_volume:
            return
        if identity is None:
            raise OSError('RESEARCH_VOLUME_NOT_CONFIGURED')
        root=self.config.root
        mount=identity.mountpoint
        if root is None or mount not in root.parents:
            raise OSError('RESEARCH_ROOT_OUTSIDE_VOLUME')
        entries=[]
        for line in self.mountinfo.read_text().splitlines():
            fields=line.split()
            separator=fields.index('-')
            if unescape(fields[4])==str(mount):
                entries.append((fields,separator))
        if len(entries)!=1:
            raise OSError('RESEARCH_MOUNT_ABSENT_OR_AMBIGUOUS')
        fields,separator=entries[0]
        if fields[separator+1]!=identity.filesystem or self.statvfs(root).f_flag & os.ST_RDONLY:
            raise OSError('RESEARCH_MOUNT_TYPE_OR_READONLY')
        if self.mount_id is not None and self.mount_id!=fields[0]:
            raise OSError('RESEARCH_MOUNT_REPLACED')
        major,minor=(int(n) for n in fields[2].split(':'))
        device=os.makedev(major,minor)
        if (self.stat(mount).st_dev!=device or self.stat(root).st_dev!=device
                or self.statvfs(root).f_fsid!=identity.fsid):
            raise OSError('RESEARCH_VOLUME_IDENTITY_MISMATCH')
        if self.config.protected_dir is not None and self.stat(self.config.protected_dir).st_dev==device:
            raise OSError('RESEARCH_VOLUME_IS_FINANCIAL_DISK')
        marker=root/'.demo-research-volume-id'
        if marker.is_symlink():
            raise OSError('RESEARCH_VOLUME_MARKER_MISMATCH')
        with marker.open() as source:
            content=source.read(128)
        if content!=identity.volume_id+'\n':
            raise OSError('RESEARCH_VOLUME_MARKER_MISMATCH')
        self.mount_id=fields[0]
