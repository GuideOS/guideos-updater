"""
Core Update Manager
Handles APT and Flatpak update operations
"""

import subprocess
import threading
import json
import time
from gi.repository import GLib
from .apt_manager import APTManager
from .flatpak_manager import FlatpakManager
from utils.logger import Logger

class UpdateManager:
    """Central manager for handling updates from different sources"""
    
    def __init__(self, parent_window=None):
        self.logger = Logger()
        self.apt_manager = APTManager(parent_window)
        self.flatpak_manager = FlatpakManager()
        
        self.updates = []
        self.is_refreshing = False
        self.callbacks = {
            'updates_found': [],
            'refresh_complete': [],
            'update_progress': [],
            'update_complete': []
        }
    
    def add_callback(self, event, callback):
        """Add callback for specific events"""
        if event in self.callbacks:
            self.callbacks[event].append(callback)
    
    def emit_signal(self, event, *args):
        """Emit signal to all registered callbacks"""
        if event in self.callbacks:
            for callback in self.callbacks[event]:
                GLib.idle_add(callback, *args)
    
    def refresh_updates(self, force_cache_update=True):
        """Refresh available updates from all sources"""
        if self.is_refreshing:
            return
        
        self.is_refreshing = True
        self.updates = []
        
        def refresh_thread():
            try:
                self.logger.info("Refreshing update information...")
                
                # Flatpak (mostly network bound) runs in parallel with APT
                flatpak_result = []
                
                def flatpak_worker():
                    flatpak_result.extend(self.flatpak_manager.get_updates())
                
                flatpak_thread = threading.Thread(target=flatpak_worker, daemon=True)
                flatpak_thread.start()
                
                # Refresh APT updates (this will automatically update the cache)
                apt_updates = self.apt_manager.get_updates()
                flatpak_thread.join()
                
                self.updates.extend(apt_updates)
                self.updates.extend(flatpak_result)
                
                self.logger.info(f"Found {len(self.updates)} available updates")
                self.emit_signal('updates_found', self.updates)
                
            except Exception as e:
                self.logger.error(f"Error refreshing updates: {e}")
            finally:
                self.is_refreshing = False
                self.emit_signal('refresh_complete')
        
        thread = threading.Thread(target=refresh_thread)
        thread.daemon = True
        thread.start()
    
    def update_package_cache(self):
        """Explicitly update package cache from all sources"""
        try:
            self.logger.info("Updating package caches...")
            
            # Update APT cache
            apt_success = self.apt_manager._update_package_cache()
            
            # Update Flatpak cache (if needed)
            flatpak_success = self.flatpak_manager.update_cache() if hasattr(self.flatpak_manager, 'update_cache') else True
            
            return apt_success and flatpak_success
            
        except Exception as e:
            self.logger.error(f"Error updating package caches: {e}")
            return False
    
    def install_updates(self, selected_updates):
        """Install selected updates"""
        def install_thread():
            try:
                self.logger.info(f"Installing {len(selected_updates)} updates...")
                
                # Separate APT and Flatpak updates
                apt_updates = [update for update in selected_updates if update['source'] == 'apt']
                flatpak_updates = [update for update in selected_updates if update['source'] == 'flatpak']
                
                total_updates = len(selected_updates)
                apt_share = 100.0 * len(apt_updates) / total_updates
                last = [None]
                
                def apt_progress(percent, label):
                    # apt reports many status lines per second, only forward visible changes
                    key = (int(percent), label)
                    if key == last[0]:
                        return
                    last[0] = key
                    self.emit_signal('update_progress', percent * apt_share / 100.0, label)
                
                apt_ok, apt_failed = self.apt_manager.install_updates(apt_updates, apt_progress)
                if flatpak_updates:
                    self.emit_signal('update_progress', apt_share, 'Flatpak')
                
                flatpak_ok, flatpak_failed = self.flatpak_manager.install_updates(flatpak_updates)
                self.emit_signal('update_progress', 100.0, 'Flatpak' if flatpak_updates else '')
                
                failed = apt_failed + flatpak_failed
                if failed:
                    self.logger.error(f"Failed to install: {', '.join(failed)}")
                else:
                    self.logger.info("All updates installed successfully")
                self.emit_signal('update_complete', apt_ok and flatpak_ok)
                
            except Exception as e:
                self.logger.error(f"Error installing updates: {e}")
                self.emit_signal('update_complete', False)
        
        thread = threading.Thread(target=install_thread)
        thread.daemon = True
        thread.start()
    
    def get_update_count(self):
        """Get count of available updates by type"""
        apt_count = len([u for u in self.updates if u['source'] == 'apt'])
        flatpak_count = len([u for u in self.updates if u['source'] == 'flatpak'])
        security_count = len([u for u in self.updates if u.get('is_security', False)])
        
        return {
            'total': len(self.updates),
            'apt': apt_count,
            'flatpak': flatpak_count,
            'security': security_count
        }