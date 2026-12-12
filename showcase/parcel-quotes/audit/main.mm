#include <iostream>
#include "audit.h"

int main() {
  // Check every admissible weight, including both sides of each 500 g step.
  for (bool express : {false, true}) {
    for (int grams = -1; grams <= 20001; ++grams) {
      if (!check_rate(grams, express)) {
        std::cerr << "Unexpected quote at " << grams << " g ("
                  << (express ? "express" : "standard") << ")\n";
        return 1;
      }
    }
  }
  std::cout << "40006 parcel quotes verified\n";
}
