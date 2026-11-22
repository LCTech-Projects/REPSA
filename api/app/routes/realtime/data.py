from flask import Blueprint, request, jsonify
from app.services.realtime.aggregator import RealtimeAggregator
from app.utils.validators import validate_country

realtime_bp = Blueprint('realtime', __name__)
aggregator = RealtimeAggregator()

@realtime_bp.route('/realtime-data', methods=['GET'])
def get_realtime_data():
    """
    Current-year statistical estimates for a country from the harmonized yearly panel.

    Uses the shared projection helpers (log-linear / logistic / bounded linear)
    on World Bank and OWID historical series. Not live grid telemetry.

    Query parameters:
    - country (required): Country name

    Returns:
    - JSON with projected values, live counters, confidence margins, and methodology
    """
    try:
        country = request.args.get('country')
        
        if not country:
            return jsonify({
                'success': False,
                'error': 'Country parameter is required'
            }), 400
        
        country = validate_country(country)
        
        # Get realtime estimates using statistical aggregation
        data = aggregator.get_realtime_estimates(country)
        
        # Check if there was an error
        if 'error' in data:
            return jsonify({
                'success': False,
                'error': data['error']
            }), 404
        
        return jsonify({
            'success': True,
            'data': data
        })
    
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({
            'success': False,
            'error': 'Internal server error',
            'message': str(e)
        }), 500

