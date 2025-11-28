"""
Base classes for client-specific implementations.
Allows easy extension for new clients without modifying core code.
"""
from abc import ABC, abstractmethod
from typing import Dict, Any, Optional, Tuple, List
from config import ClientConfig


class ClientDataFetcher(ABC):
    """Abstract base class for client-specific data fetching"""
    
    def __init__(self, config: ClientConfig):
        self.config = config
    
    @abstractmethod
    def fetch_ar_data(self, unique_id: str) -> Dict[str, Any]:
        """Fetch AR data for a given unique ID"""
        pass
    
    @abstractmethod
    def fetch_appeal_automation_data(self, claim_id: str) -> Dict[str, Any]:
        """Fetch appeal automation data"""
        pass


class ClientTemplateSelector(ABC):
    """Abstract base class for client-specific template selection"""
    
    def __init__(self, config: ClientConfig):
        self.config = config
    
    @abstractmethod
    def select_template(self, fields: Dict[str, Any], ar_notes: str) -> str:
        """Select the appropriate template based on fields and AR notes"""
        pass


class ClientValidator(ABC):
    """Abstract base class for client-specific validation"""
    
    def __init__(self, config: ClientConfig):
        self.config = config
    
    @abstractmethod
    def validate_fields(self, fields: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
        """Validate fields and return (validated_fields, errors)"""
        pass


class DefaultClientDataFetcher(ClientDataFetcher):
    """Default implementation using existing db.py functions"""
    
    def fetch_ar_data(self, unique_id: str) -> Dict[str, Any]:
        from db import fetch_db_data
        return fetch_db_data(unique_id)
    
    def fetch_appeal_automation_data(self, claim_id: str) -> Dict[str, Any]:
        from db import fetch_appeal_automation_data
        return fetch_appeal_automation_data(claim_id)


class DefaultClientTemplateSelector(ClientTemplateSelector):
    """Default implementation using existing template selection"""
    
    def select_template(self, fields: Dict[str, Any], ar_notes: str) -> str:
        from main import select_template_with_ai
        return select_template_with_ai(fields, ar_notes)


class DefaultClientValidator(ClientValidator):
    """Default implementation using existing validation"""
    
    def validate_fields(self, fields: Dict[str, Any]) -> tuple[Dict[str, Any], list[str]]:
        from models.fields import validate_with_pydantic
        return validate_with_pydantic(fields)


class ClientAdapter:
    """Adapter that provides client-specific implementations"""
    
    def __init__(self, config: ClientConfig):
        self.config = config
        self.data_fetcher = self._create_data_fetcher()
        self.template_selector = self._create_template_selector()
        self.validator = self._create_validator()
    
    def _create_data_fetcher(self) -> ClientDataFetcher:
        """Factory method to create appropriate data fetcher"""
        # Check if client has custom implementation
        client_id = self.config.client_id
        try:
            module = __import__(f"clients.{client_id}.data_fetcher", fromlist=["DataFetcher"])
            return module.DataFetcher(self.config)
        except ImportError:
            return DefaultClientDataFetcher(self.config)
    
    def _create_template_selector(self) -> ClientTemplateSelector:
        """Factory method to create appropriate template selector"""
        client_id = self.config.client_id
        try:
            module = __import__(f"clients.{client_id}.template_selector", fromlist=["TemplateSelector"])
            return module.TemplateSelector(self.config)
        except ImportError:
            return DefaultClientTemplateSelector(self.config)
    
    def _create_validator(self) -> ClientValidator:
        """Factory method to create appropriate validator"""
        client_id = self.config.client_id
        try:
            module = __import__(f"clients.{client_id}.validator", fromlist=["Validator"])
            return module.Validator(self.config)
        except ImportError:
            return DefaultClientValidator(self.config)


def get_client_adapter(client_id: Optional[str] = None):
    """Factory function to get client adapter"""
    from config import get_client_config
    config = get_client_config(client_id)
    return ClientAdapter(config)

