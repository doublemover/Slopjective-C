#include "audit.h"

@import Parcel.Quotes;

bool check_rate(int grams, bool express) {
  auto result = @Parcel.Quotes.quote_shipment(grams, express);
  match (result) {
    case .Ok(let quote): {
      if (grams < 1 || grams > 20000)
        return false;
      const unsigned first_band = express ? 950U : 600U;
      const unsigned additional_bands = static_cast<unsigned>(grams - 1) / 500U;
      return quote.cents == first_band + 100U * additional_bands &&
             quote.business_days == (express ? 2U : 5U);
    }
    case .Err(let error): {
      return (grams <= 0 && error == QuoteError::invalid_weight) ||
             (grams > 20000 && error == QuoteError::above_limit);
    }
  }
}
