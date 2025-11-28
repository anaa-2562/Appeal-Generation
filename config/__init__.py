"""
Configuration module for appeal filing system.
Supports multi-client configuration through client-specific config files.
"""
from typing import Dict, Any, Optional
import json
import os
from pathlib import Path

class ClientConfig:
    """Client-specific configuration"""
    
    def __init__(self, client_id: str, config_data: Dict[str, Any]):
        self.client_id = client_id
        self.config = config_data
        
    @property
    def campaign_id(self) -> int:
        """Campaign ID for this client"""
        return self.config.get("campaign_id", 63)
    
    @property
    def field_mappings(self) -> Dict[str, int]:
        """Field ID mappings for database fields"""
        return self.config.get("field_mappings", {})
    
    @property
    def database(self) -> Dict[str, Any]:
        """Database configuration"""
        return self.config.get("database", {})
    
    @property
    def templates(self) -> Dict[str, Any]:
        """Template configuration"""
        return self.config.get("templates", {})
    
    @property
    def llm_prompts(self) -> Dict[str, str]:
        """LLM prompt templates"""
        return self.config.get("llm_prompts", {})
    
    @property
    def file_paths(self) -> Dict[str, str]:
        """File path configurations"""
        return self.config.get("file_paths", {})
    
    @property
    def validation_rules(self) -> Dict[str, Any]:
        """Validation rules specific to this client"""
        return self.config.get("validation_rules", {})


class ConfigManager:
    """Manages client configurations"""
    
    def __init__(self, config_dir: str = "config/clients"):
        self.config_dir = Path(config_dir)
        self._configs: Dict[str, ClientConfig] = {}
        self._default_client: Optional[str] = None
        
    def load_client_config(self, client_id: str) -> ClientConfig:
        """Load configuration for a specific client"""
        if client_id in self._configs:
            return self._configs[client_id]
        
        config_path = self.config_dir / f"{client_id}.json"
        if not config_path.exists():
            # Fallback to default config if client-specific doesn't exist
            config_path = self.config_dir / "default.json"
            if not config_path.exists():
                raise ValueError(f"No configuration found for client '{client_id}' and no default.json")
        
        with open(config_path, 'r') as f:
            config_data = json.load(f)
        
        config = ClientConfig(client_id, config_data)
        self._configs[client_id] = config
        return config
    
    def get_client_config(self, client_id: Optional[str] = None) -> ClientConfig:
        """Get client configuration, using default if not specified"""
        if client_id is None:
            client_id = self._default_client or os.getenv("CLIENT_ID", "default")
        return self.load_client_config(client_id)
    
    def set_default_client(self, client_id: str):
        """Set the default client ID"""
        self._default_client = client_id


# Global config manager instance
_config_manager = None

def get_config_manager() -> ConfigManager:
    """Get the global configuration manager"""
    global _config_manager
    if _config_manager is None:
        _config_manager = ConfigManager()
    return _config_manager

def get_client_config(client_id: Optional[str] = None) -> ClientConfig:
    """Convenience function to get client configuration"""
    return get_config_manager().get_client_config(client_id)

