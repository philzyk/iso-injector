// Example Agama profile for openSUSE Leap 16.1 (for Leap 15 use suse-autoinst.xml).
// It installs without asking and ERASES THE DISK it installs on.
{
  // "openSUSE_Leap" is Leap 16.1; Leap 16.0 calls itself "Leap_16.0".
  product: { id: 'openSUSE_Leap' },
  l10n: { locale: 'en_US.UTF-8', keymap: 'us', timezone: 'UTC' },
  hostname: { static: 'unattended' },

  // Replace these. Better: a hash from "openssl passwd -6" with hashedPassword: true
  root: { password: 'CHANGE-ME-before-use-1!' },
  user: { fullName: 'Admin', userName: 'sysadmin', password: 'CHANGE-ME-before-use-1!' },

  storage: {
    drives: [
      { partitions: [{ search: '*', delete: true }, { generate: 'default' }] },
    ],
  },
  software: { packages: ['openssh'] },
  scripts: {
    post: [
      { name: 'enable-sshd', chroot: true, content: '#!/bin/bash\nsystemctl enable sshd.service\n' },
    ],
  },
}
