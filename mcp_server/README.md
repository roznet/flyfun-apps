# Euro AIP Airport Database MCP Server

This MCP (Model Context Protocol) server provides access to the Euro AIP airport database for LLM clients like ChatGPT and Claude.

## Features

The server provides the following tools (implementations live in `shared/airport_tools.py`, shared with the web chatbot):

| Tool | What it does |
|---|---|
| `get_data_coverage` | AIRAC cycle, source and airport count per country |
| `search_airports` | Search by ICAO, IATA, name or city |
| `find_airports_near_location` | Airports within a radius of an ICAO code, place or lat/lon |
| `find_airports_near_route` | Airports along a route (optional via points, time limit from departure) |
| `get_airport_details` | Full details for one airport (runways, procedures, frequencies, AIP) |
| `get_notification_for_airport` | Customs/PPR notification rules, optionally for a given day |
| `calculate_flight_distance` | Great-circle distance and flight time |
| `list_aip_fields` | The AIP fields available, with IDs and airport counts |
| `query_aip_fields` | One AIP field across airports: by country, ICAO prefix or list, text search (`contains`), change history (`changed_since`) |

The three search tools share:

- **`filters`**: airport criteria (customs, IFR, fuel, runway, restaurant, hotel, landing fee, notice hours). The list given to clients is generated from `FilterRegistry`, so it always matches what the engine accepts. Values are normalized (`restaurant: true` means `"vicinity"`); unknown filters or invalid values are reported in `filter_warnings` instead of being ignored silently, and `excluded_for_missing_data` counts airports dropped only because the data is missing.
- **`matched`** on each airport: its own value for each applied filter, so the client can tell why it matched.
- **`include_fields`**: AIP fields (e.g. `["302"]` for customs) returned with each airport.

Geographic tools return a map link in `action.url`; the bulky `visualization` block used to build it is not sent to the client.

## Setup

### Prerequisites
- Python 3.8+
- Euro AIP airport database (`airports.db`)
- Aviation rules JSON (`rules.json`)
- MCP-compatible client (ChatGPT, Claude, etc.)

### Installation

1. **Install dependencies:**
```bash
cd mcp_server
pip install -r requirements.txt
```

2. **Set data paths:**
```bash
export AIRPORTS_DB=/absolute/path/to/airports.db
export RULES_JSON=/absolute/path/to/rules.json
```

3. **Test the server:**
```bash
python main.py
```

## Usage Examples

### Example 1: Route Planning with Customs Stop
```
I am flying from EGTF to LFMD, I would like to do a stop for customs that is well positioned on the route, that has AVGAS and a restaurant.
```

**Tools used:**
- `find_airports_near_route` with route [EGTF, LFMD], distance 50nm, has_customs=true, has_avgas=true, has_restaurant=true

### Example 2: Closest Airport to Destination
```
I want to go to Beaune, which is the closest airport for a small airplane? Does it have customs and if not, which airport do you recommend to stop first?
```

**Tools used:**
- `find_closest_airport` with location="Beaune", has_hard_runway=true
- If no customs, automatically finds nearest customs airport

### Example 3: Airport Information
```
What facilities does LFMD have? What procedures are available?
```

**Tools used:**
- `get_airport_details` with icao_code="LFMD"
- `get_airport_procedures` with icao_code="LFMD"

## Configuration

### Environment Variables
- `AIRPORTS_DB`: Path to the airport database file (default: `airports.db`)
- `RULES_JSON`: Path to the aviation rules file (default: `rules.json`)

### MCP Client Configuration

For ChatGPT:
1. Go to Settings > Beta features
2. Enable "Model Context Protocol"
3. Add server configuration:
```json
{
  "mcpServers": {
    "euro-aip-airports": {
      "command": "python",
      "args": ["/path/to/mcp_server/main.py"],
      "env": {
        "AIRPORTS_DB": "/absolute/path/to/airports.db",
        "RULES_JSON": "/absolute/path/to/rules.json"
      }
    }
  }
}
```

For Claude:
1. Use Claude Desktop or API with MCP support
2. Configure similar to ChatGPT

## Deployment Options

### Local Development
- Run directly with Python
- Use for testing and development
- No authentication required

### Production Deployment

#### Option 1: Docker Container
```dockerfile
FROM python:3.9-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .
CMD ["python", "main.py"]
```

## Troubleshooting

### Common Issues

1. **Database not found**
   - Check `AIRPORTS_DB` environment variable
   - Verify database file exists and is readable

2. **Import errors**
   - Ensure euro_aip package is in Python path
   - Check all dependencies are installed

3. **MCP connection issues**
   - Verify MCP client configuration
   - Check server is running and accessible

### Debug Mode
Enable debug logging:
```bash
export LOG_LEVEL=DEBUG
python main.py
```
