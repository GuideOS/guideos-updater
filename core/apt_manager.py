"""
APT Package Manager Interface
Handles APT package operations and updates
"""

import subprocess
import json
import re
import os
import time
from utils.logger import Logger
from utils.i18n import _
from utils.policykit import PolicyKitManager
from utils.auth import SudoAuthenticator

class APTManager:
    """Manager for APT package operations"""
    
    def __init__(self, parent_window=None):
        self.logger = Logger()
        self.policykit = PolicyKitManager()
        self.authenticator = SudoAuthenticator(parent_window)
        
        # Import config settings
        try:
            from config import USE_POLICYKIT, POLICYKIT_FOR_CACHE_UPDATE, POLICYKIT_FOR_INSTALL
            self.use_policykit = USE_POLICYKIT and self.policykit.is_pkexec_available()
            self.policykit_for_cache = POLICYKIT_FOR_CACHE_UPDATE
            self.policykit_for_install = POLICYKIT_FOR_INSTALL
        except ImportError:
            self.use_policykit = self.policykit.is_pkexec_available()
            self.policykit_for_cache = False  # Don't use PolicyKit for cache updates by default
            self.policykit_for_install = True
    
    def get_updates(self):
        """Get list of available APT updates"""
        try:
            self.logger.info("Checking for APT updates...")
            
            # Always update the package cache first to ensure we have the latest information
            self.logger.info("Updating APT package cache...")
            success = self._update_package_cache()
            
            if not success:
                self.logger.error("Failed to update package lists")
                # Still try to get updates with existing cache
                self.logger.info("Continuing with existing package cache...")
            
            # Get list of upgradable packages
            result = subprocess.run(['apt', 'list', '--upgradable'], 
                                  capture_output=True, text=True)
            
            parsed = []
            lines = result.stdout.strip().split('\n')[1:]  # Skip header
            
            for line in lines:
                if not line.strip():
                    continue
                
                # Parse package info
                parts = line.split()
                if len(parts) >= 3:
                    package_name = parts[0].split('/')[0]
                    new_version = parts[1]
                    current_version = parts[5] if len(parts) > 5 else "unknown"
                    # Remove brackets from current version if present
                    current_version = current_version.strip('[]')
                    parsed.append((package_name, current_version, new_version))
            
            # Query apt-cache once for all packages instead of once per package
            names = [name for name, _, _ in parsed]
            security = self._get_security_packages(names)
            details = self._get_package_details([(name, new) for name, _, new in parsed])
            
            updates = []
            for package_name, current_version, new_version in parsed:
                is_security = package_name in security
                description, size = details.get(package_name, (_("No description available"), _("Unknown")))
                updates.append({
                    'name': package_name,
                    'current_version': current_version,
                    'new_version': new_version,
                    'source': 'apt',
                    'type': 'security' if is_security else 'regular',
                    'is_security': is_security,
                    'description': description,
                    'size': size
                })
            
            self.logger.info(f"Found {len(updates)} APT updates")
            return updates
            
        except subprocess.CalledProcessError as e:
            self.logger.error(f"Error getting APT updates: {e}")
            return []
        except Exception as e:
            self.logger.error(f"Unexpected error in APT manager: {e}")
            return []
    
    def _update_package_cache(self):
        """Update the APT package cache"""
        try:
            # Use PolicyKit if specifically enabled for cache updates
            if self.use_policykit and self.policykit_for_cache:
                self.logger.info("Updating package cache with PolicyKit...")
                success, output = self.policykit.update_package_cache()
                if not success:
                    self.logger.warning(f"PolicyKit update failed, trying sudo: {output}")
                    success, output = self.authenticator.run_sudo_command(['apt', 'update'])
                return success
            else:
                # Try to update cache with sudo authentication
                self.logger.info("Updating package cache with sudo...")
                success, output = self.authenticator.run_sudo_command(['apt', 'update'])
                if success:
                    self.logger.info("APT package cache updated successfully")
                else:
                    self.logger.error(f"Failed to update APT cache: {output}")
                return success
                
        except Exception as e:
            self.logger.error(f"Error updating APT cache: {e}")
            return False
    
    def install_update(self, update):
        """Install a specific APT update"""
        try:
            self.logger.info(f"Installing APT package: {update['name']}")
            
            # Try to install the specific version first, then fallback to package name only
            attempts = []
            
            # Attempt 1: Specific version if available
            if '=' not in update['new_version'] and update['new_version'] != 'unknown':
                attempts.append(f"{update['name']}={update['new_version']}")
            
            # Attempt 2: Just the package name (let APT choose the best version)
            attempts.append(update['name'])
            
            for attempt, package_spec in enumerate(attempts, 1):
                self.logger.info(f"Installation attempt {attempt}: {package_spec}")
                
                # Use PolicyKit for installation if enabled
                if self.use_policykit and self.policykit_for_install:
                    success, output = self.policykit.install_packages([package_spec])
                    if not success:
                        self.logger.warning(f"PolicyKit install failed, trying sudo: {output}")
                        cmd = ['apt', 'install', '-y', package_spec]
                        success, output = self.authenticator.run_sudo_command(cmd)
                else:
                    cmd = ['apt', 'install', '-y', package_spec]
                    success, output = self.authenticator.run_sudo_command(cmd)
                
                if success:
                    self.logger.info(f"Successfully installed {update['name']}")
                    return True
                else:
                    self.logger.warning(f"Attempt {attempt} failed for {package_spec}: {output}")
                    if attempt < len(attempts):
                        self.logger.info(f"Trying fallback installation method...")
                    
            self.logger.error(f"All installation attempts failed for {update['name']}")
            return False
                
        except Exception as e:
            self.logger.error(f"Error installing APT update {update['name']}: {e}")
            return False
    
    APT_INSTALL_OPTIONS = [
        '-o', 'Dpkg::Options::=--force-confdef',
        '-o', 'Dpkg::Options::=--force-confold',
        '-o', 'DPkg::Lock::Timeout=120',
        '-o', 'APT::Status-Fd=1',
    ]
    
    def install_updates(self, updates, progress_callback=None):
        """Install all given APT updates in a single apt transaction.
        
        progress_callback(percent, label) is called with 0-100 while apt is working.
        Returns (success, failed_package_names).
        """
        if not updates:
            return True, []
        
        names = [u['name'] for u in updates]
        self.logger.info(f"Installing {len(names)} APT packages in one transaction")
        cmd = ['apt', 'install', '-y'] + self.APT_INSTALL_OPTIONS + names
        
        if self.use_policykit and self.policykit_for_install:
            returncode, output = self.policykit.run_streaming(
                cmd, lambda line: self._handle_status_line(line, progress_callback))
            if returncode == 0:
                return True, []
            self.logger.warning(f"Batch install failed (exit {returncode}): {output}")
            # 126/127: authentication dismissed or pkexec failed, retrying per package would only re-prompt
            if returncode in (126, 127):
                return False, names
        else:
            success, output = self.authenticator.run_sudo_command(cmd)
            if success:
                return True, []
            self.logger.warning(f"Batch install failed: {output}")
        
        # One broken package fails the whole transaction, so isolate it by installing one by one
        self.logger.info("Retrying packages individually...")
        failed = []
        for i, update in enumerate(updates, 1):
            if progress_callback:
                progress_callback(100.0 * (i - 1) / len(updates), update['name'])
            if not self.install_update(update):
                failed.append(update['name'])
        return not failed, failed
    
    @staticmethod
    def _handle_status_line(line, progress_callback):
        """Translate apt's machine readable status lines into an overall 0-100 progress"""
        if not progress_callback:
            return
        parts = line.split(':', 3)
        if len(parts) < 4:
            return
        kind, name, percent, message = parts
        try:
            percent = float(percent)
        except ValueError:
            return
        if kind == 'dlstatus':
            # Download is the first 40% of the transaction
            progress_callback(percent * 0.4, _("Downloading packages..."))
        elif kind == 'pmstatus':
            label = _("Installing packages...") if name == 'dpkg-exec' else name
            progress_callback(40 + percent * 0.6, label)
    
    def _get_security_packages(self, package_names):
        """Return the set of packages whose policy mentions a security repository"""
        if not package_names:
            return set()
        try:
            result = subprocess.run(['apt-cache', 'policy'] + package_names,
                                  capture_output=True, text=True)
            security = set()
            current = None
            for line in result.stdout.split('\n'):
                if line and not line[0].isspace() and line.endswith(':'):
                    current = line[:-1]
                elif current and 'security' in line.lower():
                    security.add(current)
            return security
        except Exception:
            return set()
    
    def _get_package_details(self, packages):
        """Return {name: (description, size)} for (name, version) pairs using a single apt-cache call"""
        details = {}
        if not packages:
            return details
        try:
            result = subprocess.run(['apt-cache', 'show'] + [f"{n}={v}" for n, v in packages],
                                  capture_output=True, text=True)
            for record in result.stdout.split('\n\n'):
                name = description = size = None
                for line in record.split('\n'):
                    if line.startswith('Package:'):
                        name = line.split(':', 1)[1].strip()
                    elif description is None and re.match(r'Description(-[A-Za-z_]+)?:', line):
                        description = line.split(':', 1)[1].strip()
                    elif line.startswith('Size:') and size is None:
                        try:
                            size = self._format_size(int(line.split(':', 1)[1].strip()))
                        except ValueError:
                            pass
                if name and name not in details:
                    details[name] = (description or _("No description available"), size or _("Unknown"))
        except Exception:
            pass
        return details
    
    def _format_size(self, bytes_size):
        """Format size in human readable format"""
        for unit in ['B', 'KB', 'MB', 'GB']:
            if bytes_size < 1024.0:
                return f"{bytes_size:.1f} {unit}"
            bytes_size /= 1024.0
        return f"{bytes_size:.1f} TB"