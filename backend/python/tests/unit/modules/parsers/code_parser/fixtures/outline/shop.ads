with Ada.Strings.Unbounded; use Ada.Strings.Unbounded;

package Shop is

   type Money is range 0 .. 1_000_000;

   type Basket is record
      Count : Natural := 0;
   end record;

   function Add (A, B : Money) return Money;
   function Discount (Amount : Money; Percent : Natural) return Money;
   procedure Report (Total : Money);
   procedure Reset (Cart : in out Basket);

end Shop;
